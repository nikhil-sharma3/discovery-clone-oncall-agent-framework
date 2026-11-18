"""Read-only bridge to approved external MCP tools."""

from __future__ import annotations

import asyncio
import atexit
import base64
import binascii
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote, urlsplit

from google.protobuf import descriptor_pb2, descriptor_pool, json_format, message_factory
from google.protobuf.message import DecodeError
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from pydantic import AnyUrl, TypeAdapter

from src.config import RemoteReadOnlyMcpConfig
from src.llm.run_context import current_request_context
from src.services.metrics import call_mcp, mcp_connection

logger = logging.getLogger(__name__)

_MCP_DISCOVERY_TIMEOUT_SECONDS = 60
_MCP_DISCOVERY_ATTEMPTS = 3
_MAX_LINKED_MCP_RESOURCES = 5

_READ_PREFIXES = (
    "get",
    "list",
    "search",
    "query",
    "read",
    "find",
    "describe",
    "fetch",
    "lookup",
    "history",
    "inspect",
    "status",
    "whoami",
    "count",
    "aggregate",
    "grep",
    "glob",
    "schema",
)
_MUTATING_NAME_PARTS = {
    "abort",
    "approve",
    "cancel",
    "configure",
    "create",
    "delete",
    "deploy",
    "disable",
    "edit",
    "enable",
    "exec",
    "execute",
    "shell",
    "invoke",
    "merge",
    "modify",
    "mute",
    "pause",
    "patch",
    "promote",
    "remove",
    "restart",
    "retry",
    "rollback",
    "run",
    "set",
    "start",
    "stop",
    "submit",
    "trigger",
    "unmute",
    "update",
    "write",
}

# Audited domain readers in hotstar/eks-mcp-server. manage_resource is narrowed
# to read in both the model schema and _validate_scope before every remote call.
_EKS_DOMAIN_READS = {
    "get_platform_architecture",
    "get_cluster_context",
    "trace_service_path",
    "get_scaling_status",
    "get_karpenter_status",
    "find_metric_source",
    "query_metrics",
    "diagnose_service",
    "inspect_workload",
    "get_observability_config",
    "get_node_distribution",
    "manage_resource",
    "count_resources",
    "list_resources",
    "filter_resources",
}

# Bifrost can advertise unrelated providers on the same endpoint. Slack's
# audited readers are accepted by canonical name; write hints cannot override it.
_SLACK_READS = {
    "list_channel_members", "read_canvas", "read_channel", "read_file", "read_thread",
    "search_channels", "search_emojis", "search_public", "search_public_and_private", "search_users",
}


class ReadOnlyMcpClient:
    """Discover one MCP server and expose only read-only tools within scope."""

    def __init__(self, config: RemoteReadOnlyMcpConfig):
        self.config = config
        mcp_connection(config.server, False)
        self._session: ClientSession | None = None
        self._session_entered = False
        self._transport_cm = None
        self._transport_entered = False
        self._available_tools: list[Any] = []
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever,
            daemon=True,
            name=f"{config.server}-mcp",
        )
        self._thread.start()
        try:
            asyncio.run_coroutine_threadsafe(self._connect(), self._loop).result(timeout=_MCP_DISCOVERY_TIMEOUT_SECONDS)
            atexit.register(self.close)
        except Exception as exc:  # noqa: BLE001 - report unavailable optional MCP
            logger.error("[%s_mcp] connection failed: %r", config.server, exc)
            self.close()

    @property
    def available_tools(self) -> list[Any]:
        return list(self._available_tools)

    def approved_name(self, remote_name: str) -> str | None:
        return self._approved_name(remote_name)

    @staticmethod
    def log_unsupported_tool(remote_name: str, reason: str) -> None:
        logger.warning(
            "[remote_mcp] skipping unsupported MCP schema tool=%s: %s",
            remote_name,
            reason,
        )

    async def _connect(self) -> None:
        for attempt in range(1, _MCP_DISCOVERY_ATTEMPTS + 1):
            try:
                await self._connect_once()
                return
            except Exception as exc:
                await self._reset_connection()
                if attempt == _MCP_DISCOVERY_ATTEMPTS:
                    logger.error(
                        "[%s_mcp] discovery failed after %d attempts: %r",
                        self.config.server,
                        attempt,
                        exc,
                    )
                    raise
                logger.warning(
                    "[%s_mcp] discovery attempt %d/%d failed: %r; retrying",
                    self.config.server,
                    attempt,
                    _MCP_DISCOVERY_ATTEMPTS,
                    exc,
                )
                await asyncio.sleep(attempt)

    async def _connect_once(self) -> None:
        self._transport_cm = streamablehttp_client(
            self.config.base_url,
            headers={self.config.api_key_header: self.config.api_key},
        )
        read_stream, write_stream, _ = await self._transport_cm.__aenter__()
        self._transport_entered = True
        self._session = ClientSession(read_stream, write_stream)
        await self._session.__aenter__()
        self._session_entered = True
        await self._session.initialize()
        self._available_tools = list((await self._session.list_tools()).tools)
        discovered = [tool.name for tool in self._available_tools]
        enabled = [tool.name for tool in self._available_tools if self._approved_name(tool.name) is not None]
        mcp_connection(self.config.server, True, len(enabled))
        logger.info(
            "[%s_mcp] connected discovered=%d approved_read_tools=%d",
            self.config.server,
            len(discovered),
            len(enabled),
        )

    async def _reset_connection(self) -> None:
        mcp_connection(self.config.server, False)
        if self._session is not None and self._session_entered:
            try:
                await self._session.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - best-effort retry cleanup
                logger.debug("[%s_mcp] session cleanup failed: %r", self.config.server, exc)
        if self._transport_cm is not None and self._transport_entered:
            try:
                await self._transport_cm.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - best-effort retry cleanup
                logger.debug("[%s_mcp] transport cleanup failed: %r", self.config.server, exc)
        self._session = None
        self._session_entered = False
        self._transport_cm = None
        self._transport_entered = False
        self._available_tools = []

    def _approved_name(self, remote_name: str) -> str | None:
        canonical = _canonical_remote_name(self.config.server, remote_name)
        annotations = _tool_annotations(self._available_tools, remote_name)
        if self.config.server == "harness" and canonical == "diagnose":
            # Treat diagnose as read-only unless the server marks it destructive.
            if isinstance(annotations, dict):
                destructive = annotations.get("destructiveHint") is True
                read_only = annotations.get("readOnlyHint")
            else:
                destructive = getattr(annotations, "destructiveHint", None) is True
                read_only = getattr(annotations, "readOnlyHint", None)
            return canonical if not destructive and read_only is not False else None
        if is_read_only_tool_name(remote_name, self.config.server, annotations):
            return canonical
        return None

    def call_tool(
        self,
        remote_name: str,
        arguments: dict[str, Any],
        *,
        allowed_repositories: set[str],
    ) -> str:
        if self._approved_name(remote_name) is None:
            return f"Error: MCP tool {remote_name!r} is not approved as read-only"
        scope_error = _validate_scope(self.config.server, remote_name, arguments, allowed_repositories)
        if scope_error:
            return f"Error: {scope_error}"
        if self._session is None:
            return f"Error: {self.config.server} MCP is not connected"

        try:
            result = asyncio.run_coroutine_threadsafe(
                call_mcp(self._session, remote_name, arguments, provider=self.config.server), self._loop
            ).result(timeout=60)
            request_context = current_request_context.get(None)
            content_store = (
                request_context.request_state.setdefault("_mcp_content_outputs", {})
                if request_context is not None else None
            )
            result = asyncio.run_coroutine_threadsafe(
                _resolve_linked_resources(self._session, result), self._loop
            ).result(timeout=30)
            text = _render_result(result, content_store=content_store)
            return text
        except TimeoutError:
            return f"Error: {self.config.server} MCP call timed out (60s)"
        except Exception as exc:  # noqa: BLE001 - surface remote read errors
            logger.warning(
                "[%s_mcp] tool call failed tool=%s: %s",
                self.config.server,
                remote_name,
                exc,
            )
            return f"Error: {self.config.server} MCP call failed: {exc}"

    def close(self) -> None:
        if not self._loop.is_running():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._close(), self._loop).result(timeout=5)
        except Exception as exc:  # noqa: BLE001 - best effort shutdown
            logger.debug("[%s_mcp] shutdown failed: %s", self.config.server, exc)
        self._loop.call_soon_threadsafe(self._loop.stop)

    async def _close(self) -> None:
        await self._reset_connection()


def _normalize_name(value: str) -> str:
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return re.sub(r"[^a-zA-Z0-9]+", "_", value).strip("_").lower()


def _canonical_remote_name(server: str, remote_name: str) -> str:
    normalized = _normalize_name(remote_name)
    server_name = _normalize_name(server)
    prefixes = {
        f"{server_name}_",
        f"bifrost_{server_name}_",
        f"mcp_{server_name}_",
        f"rovo_{server_name}_",
    }
    if server == "harness":
        prefixes.add("harness_")
    if server == "eks":
        prefixes.update({"eks_mcp_", "eks_mcp_server_", "kubernetes_", "k8s_"})
    changed = True
    while changed:
        changed = False
        for prefix in sorted(prefixes, key=len, reverse=True):
            if normalized.startswith(prefix):
                normalized = normalized[len(prefix) :]
                changed = True
    return normalized


def _tool_annotations(available_tools: list[Any], remote_name: str) -> Any:
    tool = next(
        (tool for tool in available_tools if getattr(tool, "name", None) == remote_name),
        None,
    )
    return getattr(tool, "annotations", None)


def is_read_only_tool_name(name: str, server: str, annotations: Any = None) -> bool:
    if isinstance(annotations, dict):
        read_only_hint = annotations.get("readOnlyHint")
        destructive_hint = annotations.get("destructiveHint")
    else:
        read_only_hint = getattr(annotations, "readOnlyHint", None)
        destructive_hint = getattr(annotations, "destructiveHint", None)
    if destructive_hint is True or read_only_hint is False:
        return False

    canonical = _canonical_remote_name(server, name)
    if server == "slack":
        return canonical in _SLACK_READS
    if server == "eks":
        # Connectivity tests create probe pods; exec can run arbitrary commands.
        # Do not trust a mistakenly applied readOnlyHint for these operations.
        if canonical in {"test_connectivity", "exec_in_pod"}:
            return False
        if canonical in _EKS_DOMAIN_READS:
            return True
    words = canonical.split("_")
    if server == "harness" and words and words[0] in {"pipeline", "execution", "deployment"}:
        words = words[1:]
    if not words or _MUTATING_NAME_PARTS.intersection(words):
        return False
    if read_only_hint is True:
        return True
    return words[0] in _READ_PREFIXES or canonical == "hd_schema"


def _validate_scope(  # noqa: C901
    server: str,
    remote_name: str,
    arguments: dict[str, Any],
    allowed_repositories: set[str],
) -> str | None:
    if server == "eks":
        canonical = _canonical_remote_name(server, remote_name)
        if canonical in {"exec_in_pod", "test_connectivity"}:
            return "EKS command execution and pod-creating probes are disabled"
        if canonical == "manage_resource":
            if arguments.get("operation", "read") != "read" or arguments.get("body"):
                return "EKS manage_resource only permits operation=read with no mutation body"
        if arguments.get("operation") not in {None, "read", "get", "list", "describe"}:
            return "EKS diagnostic tools cannot perform mutating operations"
        if any(arguments.get(key) for key in ("command", "commands", "shell", "script")):
            return "EKS arbitrary command execution is disabled"
        if canonical in _EKS_DOMAIN_READS - {"get_platform_architecture"}:
            if not str(arguments.get("cluster_name") or "").strip():
                return "EKS cluster_name is unresolved. Resolve the exact target from inventory/Harness before live reads."
        if str(arguments.get("kind", "")).lower() in {"secret", "secrets"}:
            return "EKS Secret resource reads are excluded from diagnostic tools"
        return None
    if server == "harness":
        canonical = _canonical_remote_name(server, remote_name)
        types = arguments.get("resource_types") or [arguments.get("resource_type", "")]
        types = {str(value).lower() for value in types}
        mandatory_project = bool(types & {"deploy", "deployment", "execution", "pipeline"})
        scoped_resources = bool(types & {"service", "environment", "infrastructure"})
        explicit_shared_scope = arguments.get("resource_scope") in {"account", "org"}
        if canonical in {"search", "list", "get", "status"} and (
            mandatory_project or (scoped_resources and not explicit_shared_scope)
        ):
            if not arguments.get("url") and not (arguments.get("org_id") and arguments.get("project_id")):
                return (
                    "Harness project scope is unresolved. Discover orgIdentifier, projectIdentifier "
                    "and pipeline/service identifiers in hotstar/harness-ng-projects using repository_wiki_context, "
                    "repository_search and repository_read_files, then retry with those IDs. "
                    "Do not interpret this as an empty deployment result or ask the user for IDs before repository discovery."
                )
        return None

    if server == "sourcebot":
        repo = str(arguments.get("repo", arguments.get("repository", ""))).strip()
        canonical = _canonical_remote_name(server, remote_name)
        if canonical == "list_repos":
            return None
        if not repo:
            return "Sourcebot code tools must target one explicit owner/repository"
        normalized_repo = repo.removeprefix("https://").removeprefix("github.com/").strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", normalized_repo):
            return "Sourcebot code tools must target one explicit owner/repository"
        owner, slug = normalized_repo.split("/", 1)
        if owner.lower() == "hotstar" and slug in allowed_repositories:
            arguments["repo"] = f"github.com/hotstar/{slug}"
        else:
            # Team scopes guide the first search. Sourcebot can read other
            # explicitly named repositories when cross-repo evidence is needed.
            arguments["repo"] = f"github.com/{owner}/{slug}"
        return None

    if server == "github":
        normalized = _normalize_name(remote_name)
        if _canonical_remote_name(server, remote_name) == "get_me":
            return None
        if _canonical_remote_name(server, remote_name) == "search_repositories":
            return None
        repo = str(arguments.get("repo") or arguments.get("repository") or arguments.get("repository_name") or "").strip()
        owner = str(arguments.get("owner", "")).strip()
        if repo or owner:
            repo_path = repo.removeprefix("https://github.com/").removeprefix("github.com/").strip("/")
            repo_parts = repo_path.split("/") if repo_path else []
            slug = repo_parts[-1] if repo_parts else ""
            inferred_owner = owner or (repo_parts[-2] if len(repo_parts) > 1 else "hotstar")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", inferred_owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", slug):
                return "GitHub tools must identify one explicit owner/repository"
            return None

        query = str(arguments.get("query") or arguments.get("q") or arguments.get("search_query") or "")
        if "search" in normalized or "query" in normalized:
            scopes = re.findall(r"(?:^|\s)repo:([^\s]+)", query)
            if (
                len(scopes) != 1
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", scopes[0])
                or re.search(r"(?:\bNOT\s+|-)repo:", query, re.IGNORECASE)
            ):
                return (
                    "GitHub search requires exactly one positive "
                    "repo:<owner>/<repository> qualifier. Search "
                    "multiple repositories with separate calls; "
                    "unscoped org-wide code search is not supported."
                )
            return None
        return "GitHub tools must identify one explicit repository or use repository-scoped code search"

    return None


_MCP_CONTENT_REF_PREFIX = "\n[mcp-content-for-model:"
_MAX_MCP_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_REQUEST_MCP_IMAGE_BYTES = 40 * 1024 * 1024
_SUPPORTED_MCP_FILE_TYPES = {
    "application/pdf", "application/json", "application/har+json", "application/x-har",
    "application/xml", "application/javascript",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation", "application/msword", "application/vnd.ms-excel",
    "application/vnd.ms-powerpoint", "application/rtf", "application/csv", "application/tsv",
    "application/x-iif", "text/plain", "text/markdown",
    "text/csv", "text/tsv", "text/xml", "text/html", "text/rtf", "text/x-yaml", "application/x-yaml",
}
_SUPPORTED_MCP_FILE_EXTENSIONS = {
    ".pdf", ".json", ".xml", ".js", ".ts", ".txt", ".md", ".csv", ".tsv", ".iif",
    ".doc", ".docx", ".dot", ".odt", ".rtf", ".ppt", ".pptx", ".pot", ".pps",
    ".xls", ".xlsx", ".xla", ".xlb", ".xlc", ".xlm", ".xlt", ".xlw", ".yaml", ".yml",
    ".html", ".htm", ".sql", ".py", ".go", ".rs", ".sh", ".diff", ".patch", ".log",
    ".har", ".jsonl", ".ndjson", ".toml", ".ini", ".conf", ".cfg", ".properties",
    ".proto", ".graphql", ".gql", ".ipynb", ".chls",
}
_PIL_FORMAT_MIME_TYPES = {
    "PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif",
}
_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".ico"}
_IMAGE_EXTENSION_MIME_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".gif": "image/gif", ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
    ".ico": "image/x-icon",
}
_TEXT_EXTENSION_MIME_TYPES = {
    ".har": "application/json", ".jsonl": "application/json", ".ndjson": "application/json",
    ".toml": "text/plain", ".ini": "text/plain", ".conf": "text/plain", ".cfg": "text/plain",
    ".properties": "text/plain", ".proto": "text/plain", ".graphql": "text/plain", ".gql": "text/plain",
    ".ipynb": "application/json",
}


def _field(value: Any, name: str, default: Any = None) -> Any:
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _contains_attachment_metadata(value: Any) -> bool:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return False
    if isinstance(value, dict):
        keys = {str(key).lower() for key in value}
        attachment_record = (
            ("filename" in keys or "name" in keys or "title" in keys)
            and any(key in keys for key in ("mimetype", "mediatype", "mime_type"))
            and any(key in keys for key in ("size", "filesize", "content", "download", "_links"))
        )
        attachment_record |= (
            str(value.get("type", "")).lower() == "attachment"
            and any(key in keys for key in ("title", "filename", "name"))
            and any(key in keys for key in ("extensions", "metadata", "_links"))
        )
        if attachment_record and value.get("blob") is None and value.get("data") is None:
            return True
        return any(_contains_attachment_metadata(item) for item in value.values())
    if isinstance(value, list | tuple):
        return any(_contains_attachment_metadata(item) for item in value)
    return False


def _chls_filename(value: Any) -> str:  # noqa: C901
    """Find a CHLS filename in the metadata that accompanies a binary resource."""
    return _attachment_filename(value, ".chls")


def _har_filename(value: Any) -> str:
    """Find a HAR filename in the metadata that accompanies a binary resource."""
    return _attachment_filename(value, ".har")


def _attachment_filename(value: Any, extension: str) -> str:  # noqa: C901
    """Find a named attachment recursively, including JSON-encoded metadata."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            match = re.search(
                rf"(?:filename|title|name)\s*[:=]\s*[\"']?([^\s\"']+{re.escape(extension)})\b",
                value,
                re.IGNORECASE,
            )
            return match.group(1) if match else ""
    if isinstance(value, dict):
        for key in ("filename", "name", "title"):
            candidate = str(value.get(key) or "").strip()
            if _extension(candidate) == extension:
                return unquote(urlsplit(candidate).path).rsplit("/", 1)[-1]
        for item in value.values():
            filename = _attachment_filename(item, extension)
            if filename:
                return filename
    elif isinstance(value, list | tuple):
        for item in value:
            filename = _attachment_filename(item, extension)
            if filename:
                return filename
    return ""


async def _resolve_linked_resources(session: ClientSession, result: Any) -> Any:
    """Read a bounded number of resources explicitly linked by a tool result."""
    contents = list(_field(result, "content", []) or [])
    links = [item for item in contents if _field(item, "type") == "resource_link"]
    if not links:
        return result

    resolved: list[Any] = []
    for link in links[:_MAX_LINKED_MCP_RESOURCES]:
        uri = str(_field(link, "uri", ""))
        label = str(_field(link, "name") or _field(link, "title") or "linked resource")[:160]
        try:
            resource_result = await asyncio.wait_for(
                session.read_resource(TypeAdapter(AnyUrl).validate_python(uri)),
                timeout=5,
            )
            for resource in _field(resource_result, "contents", []) or []:
                resource_uri = _field(resource, "uri", uri)
                filename = str(_field(link, "name") or _field(link, "title") or "")
                if _field(resource, "blob") is not None:
                    parsed_path = unquote(urlsplit(str(resource_uri)).path)
                    filename = filename or parsed_path.rsplit("/", 1)[-1]
                    resource = SimpleNamespace(
                        uri=resource_uri,
                        mimeType=_field(resource, "mimeType") or _field(link, "mimeType"),
                        blob=_field(resource, "blob"),
                        filename=filename,
                    )
                resolved.append(SimpleNamespace(type="resource", resource=resource))
        except Exception as exc:  # noqa: BLE001 - keep metadata and report the failed read
            resolved.append(SimpleNamespace(type="text", text=f"[Could not read MCP resource {label}: {type(exc).__name__}]"))
    if len(links) > _MAX_LINKED_MCP_RESOURCES:
        resolved.append(SimpleNamespace(
            type="text",
            text=(
                f"[Only {_MAX_LINKED_MCP_RESOURCES} linked MCP resources were read; "
                f"{len(links) - _MAX_LINKED_MCP_RESOURCES} remain.]"
            ),
        ))
    contents = [item for item in contents if _field(item, "type") != "resource_link"] + resolved
    return SimpleNamespace(
        structuredContent=_field(result, "structuredContent"),
        content=contents,
        isError=_field(result, "isError", False),
    )


def _render_result(result: Any, *, content_store: dict[str, dict[str, str]] | None = None) -> str:  # noqa: C901
    pieces: list[str] = []
    structured = _field(result, "structuredContent")
    fallback_chls_filename = _chls_filename(structured)
    fallback_har_filename = _har_filename(structured)
    if not fallback_chls_filename:
        fallback_chls_filename = next(
            (
                filename
                for item in _field(result, "content", []) or []
                if (filename := _chls_filename(_field(item, "text")))
            ),
            "",
        )
    if not fallback_har_filename:
        fallback_har_filename = next(
            (
                filename
                for item in _field(result, "content", []) or []
                if (filename := _har_filename(_field(item, "text")))
            ),
            "",
        )
    has_binary_content = False
    if structured is not None:
        pieces.append(json.dumps(structured, ensure_ascii=False, default=str))
    for item in _field(result, "content", []) or []:
        item_type = _field(item, "type")
        item_text = _field(item, "text")
        if item_type == "image" or (item_type == "resource" and _field(_field(item, "resource"), "blob") is not None):
            has_binary_content = True
        if isinstance(item_text, str):
            # Many MCP servers serialize structuredContent again as a text
            # block. Joining both creates two JSON documents, doubles tokens,
            # and breaks consumers expecting a single JSON result.
            if structured is not None:
                try:
                    if json.loads(item_text) == structured:
                        continue
                except (ValueError, TypeError):
                    pass
            pieces.append(item_text)
        elif item_type in {"image", "audio"}:
            if content_store is None:
                pieces.append(f"[MCP returned {item_type} content, but no request content context is available]")
            else:
                mime_type = str(_field(item, "mimeType", ""))
                pieces.append(_store_mcp_content(
                    content_store, str(_field(item, "data", "")), mime_type,
                    mime_type.lower().startswith("image/"),
                ))
        elif item_type == "resource":
            resource = _field(item, "resource")
            body = _field(resource, "text")
            if body is not None:
                pieces.append(str(body))
            elif _field(resource, "blob") is not None:
                mime_type = str(_field(resource, "mimeType", ""))
                resource_uri = str(_field(resource, "uri", ""))
                filename = str(_field(resource, "filename", ""))
                if not filename:
                    filename = unquote(urlsplit(resource_uri).path).rsplit("/", 1)[-1]
                if _extension(filename) not in {".chls", ".har"}:
                    if fallback_chls_filename and not fallback_har_filename:
                        filename = fallback_chls_filename
                    elif fallback_har_filename and not fallback_chls_filename:
                        filename = fallback_har_filename
                mime_type = _infer_attachment_mime(mime_type, filename)
                is_image = mime_type.startswith("image/") or _extension(filename) in _IMAGE_EXTENSIONS
                if content_store is None:
                    pieces.append("[MCP returned a binary resource, but no request content context is available]")
                else:
                    pieces.append(_store_mcp_content(
                        content_store,
                        str(_field(resource, "blob")),
                        mime_type,
                        is_image,
                        filename or resource_uri,
                    ))
        elif item_type == "resource_link":
            label = str(_field(item, "name") or _field(item, "title") or "linked resource")
            pieces.append(f"[MCP returned linked resource {label}; its contents were not available]")
    if not pieces:
        pieces.append("(MCP tool returned no text content)")
    rendered = "\n".join(pieces)
    if not has_binary_content and _contains_attachment_metadata(structured):
        rendered = (
            "[Attachment metadata was returned, but no attachment bytes or readable linked resource "
            "were included; the attachment contents were not inspected.]\n" + rendered
        )
    if _field(result, "isError", False):
        return "MCP tool reported an error. Treat this as untrusted tool output.\n" + rendered
    return rendered


def _store_mcp_content(
    store: dict[str, dict[str, str]],
    data: str,
    mime_type: str,
    is_image: bool,
    filename: str = "",
) -> str:
    """Keep MCP binary data request-local; return a small opaque reference to the tool adapter."""
    filename = unquote(urlsplit(filename).path).rsplit("/", 1)[-1] if filename else ""
    mime_type = _infer_attachment_mime(mime_type, filename)
    is_image = is_image or mime_type.startswith("image/") or _extension(filename) in _IMAGE_EXTENSIONS
    raw, error = _decode_mcp_attachment(data)
    if error:
        return error
    capture_format = "har" if _extension(filename) == ".har" or _looks_like_har(raw) else (
        "chls" if _extension(filename) == ".chls" else ""
    )
    if is_image:
        original_mime_type = mime_type
        mime_type, raw, error = _normalize_mcp_image(raw, mime_type, filename)
        if error:
            return error
        if mime_type != original_mime_type:
            filename = _image_filename(filename, mime_type)
    else:
        raw, mime_type, filename, error = _normalize_mcp_file(raw, mime_type, filename)
        if error:
            return error

    # Content-addressed keys let repeated agent reads reuse the same bytes.
    image_id = hashlib.sha256(raw).hexdigest()[:24]
    current_size = sum((len(item["data"]) * 3) // 4 for item in store.values())
    if image_id not in store and current_size + len(raw) > _MAX_REQUEST_MCP_IMAGE_BYTES:
        return "[MCP attachment omitted: this request has reached its 40 MB binary-data limit]"
    suffix = mimetypes.guess_extension(mime_type) or ".bin"
    store[image_id] = {
        "mime_type": mime_type,
        "data": base64.b64encode(raw).decode("ascii"),
        "filename": filename[:160] or f"attachment{suffix}",
        "kind": "image" if is_image else "file",
    }
    if capture_format and not is_image:
        context = current_request_context.get(None)
        if context is not None:
            evidence_id = f"mcp-attachment-{image_id}"
            analysis_text, index_summary = _index_network_capture(raw, capture_format)
            if analysis_text:
                context.request_state.setdefault("_evidence_outputs", {})[evidence_id] = analysis_text
                store[image_id]["analysis_evidence_id"] = evidence_id
                store[image_id]["analysis_format"] = capture_format
                store[image_id]["analysis_index"] = index_summary
    return f"{_MCP_CONTENT_REF_PREFIX}{image_id}]"


def _index_network_capture(raw: bytes, capture_format: str) -> tuple[str, str]:
    """Build bounded searchable evidence so captures are read in model-sized stages."""
    if capture_format == "chls":
        text = raw.decode("utf-8", errors="replace")[:_HAR_MAX_TOTAL_CHARS]
        index_lines = [line for line in text.splitlines() if re.match(r"^\[\d+\] ", line)]
        index = "\n".join(index_lines)[:_HAR_INDEX_MAX_CHARS]
        return text, index

    try:
        archive = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "", ""
    log = archive.get("log") if isinstance(archive, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    if not isinstance(entries, list):
        return "", ""

    counts: dict[tuple[str, str], int] = {}
    index_lines: list[str] = []
    transactions: list[str] = []
    used_chars = 0
    for number, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        request = entry.get("request") if isinstance(entry.get("request"), dict) else {}
        response = entry.get("response") if isinstance(entry.get("response"), dict) else {}
        method = str(request.get("method") or "?")
        url = str(request.get("url") or "?")
        status = response.get("status", "?")
        parsed_url = urlsplit(url)
        route = (parsed_url.netloc or "?") + (parsed_url.path or "/")
        counts[(method, route)] = counts.get((method, route), 0) + 1
        content = response.get("content") if isinstance(response.get("content"), dict) else {}
        mime_type = str(content.get("mimeType") or "")
        index_lines.append(f"[{number}] {method} {route} -> {status} {mime_type}".strip())
        transaction = {
            "index": number,
            "startedDateTime": entry.get("startedDateTime"),
            "time_ms": entry.get("time"),
            "request": {
                "method": method,
                "url": url,
                "headers": _har_important_headers(request.get("headers")),
                "body": _har_capture_body(
                    request.get("postData"), request.get("headers"), url, method, "request"
                ),
            },
            "response": {
                "status": status,
                "statusText": response.get("statusText"),
                "headers": _har_important_headers(response.get("headers")),
                "body": _har_capture_body(
                    content, response.get("headers"), url, method, "response"
                ),
            },
        }
        encoded = json.dumps(transaction, ensure_ascii=False, separators=(",", ":"))
        if used_chars + len(encoded) > _HAR_MAX_TOTAL_CHARS:
            transactions.append("[capture evidence truncated at the local indexing limit]")
            break
        transactions.append(encoded)
        used_chars += len(encoded)

    summary = [
        f"HAR index: {len(entries)} transactions; {len(counts)} distinct method/route pairs.",
        *(f"{method} {route}: {count}" for (method, route), count in sorted(counts.items())),
    ]
    index_summary = "\n".join([*summary, "Transactions:", *index_lines])
    if len(index_summary) > _HAR_INDEX_MAX_CHARS:
        index_summary = index_summary[:_HAR_INDEX_MAX_CHARS] + (
            "\n[index excerpt shortened; retrieve transaction evidence by offset or pattern]"
        )
    return "\n".join([*summary, "TRANSACTIONS", *transactions]), index_summary


def _har_important_headers(headers: Any) -> dict[str, str]:
    if not isinstance(headers, list):
        return {}
    return {
        str(header.get("name")): str(header.get("value", ""))[:300]
        for header in headers
        if isinstance(header, dict)
        and str(header.get("name", "")).lower() in _HAR_IMPORTANT_HEADERS
    }


def _har_capture_body(  # noqa: C901
    body: Any,
    headers: Any,
    url: str,
    method: str,
    side: str,
) -> str:
    if not isinstance(body, dict):
        return "[no body]"
    text = body.get("text")
    if not isinstance(text, str) or not text:
        return "[no body]"
    mime_type = str(body.get("mimeType") or "")
    header_text = " ".join(
        f"{header.get('name', '')}: {header.get('value', '')}"
        for header in headers or []
        if isinstance(header, dict)
    )
    encoded = re.sub(r"\s+", "", text)
    is_base64 = str(body.get("encoding", "")).lower() == "base64"
    if "proto" in mime_type.lower() or "protobuf" in mime_type.lower():
        try:
            if not is_base64 and len(encoded) % 4 == 0:
                try:
                    base64.b64decode(encoded, validate=True)
                    is_base64 = True
                except binascii.Error:
                    pass
            raw = base64.b64decode(encoded, validate=True) if is_base64 else text.encode("latin-1")
        except (binascii.Error, UnicodeEncodeError, ValueError):
            return "[protobuf body has invalid encoding]"
        message_name, alternatives = _resolve_charles_proto_type(
            urlsplit(url).path,
            method,
            side,
            f"{mime_type} {header_text}",
            _charles_proto_message_names(),
        )
        if not message_name:
            alternatives_text = ", ".join(alternatives)
            return "[protobuf type unresolved" + (f": {alternatives_text}" if alternatives_text else "") + "]"
        try:
            message = _charles_proto_message_class(message_name)()
            message.ParseFromString(raw)
            decoded = json_format.MessageToJson(
                message,
                preserving_proto_field_name=True,
                descriptor_pool=_charles_proto_descriptor_pool(),
                indent=2,
            )
            return decoded[:_HAR_MAX_BODY_CHARS] + (
                " [body excerpt shortened]" if len(decoded) > _HAR_MAX_BODY_CHARS else ""
            )
        except (OSError, ValueError, DecodeError, json_format.ParseError, json_format.SerializeToJsonError) as exc:
            return f"[protobuf decode failed for {message_name}: {type(exc).__name__}]"
    if is_base64:
        try:
            text = base64.b64decode(encoded, validate=True).decode("utf-8", errors="replace")
        except (binascii.Error, ValueError):
            return f"[opaque base64 body omitted; encoded_chars={len(text)}]"
    if "json" in mime_type.lower():
        try:
            text = json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
        except (ValueError, TypeError):
            pass
    return text[:_HAR_MAX_BODY_CHARS] + (" [body excerpt shortened]" if len(text) > _HAR_MAX_BODY_CHARS else "")


def _normalize_mcp_file(raw: bytes, mime_type: str, filename: str) -> tuple[bytes, str, str, str]:
    valid_har = _looks_like_har(raw)
    is_har = (
        _extension(filename) == ".har"
        or mime_type in {"application/har+json", "application/x-har"}
        or valid_har
    )
    if is_har:
        if not valid_har:
            return raw, mime_type, filename, "[HAR attachment could not be parsed as a HAR JSON archive.]"
        if not filename:
            filename = "attachment.har"
        elif _extension(filename) not in {".har", ".json"}:
            stem = filename.rsplit(".", 1)[0] if "." in filename else filename
            filename = f"{stem or 'attachment'}.har"
        return raw, "application/json", filename, ""
    if not _is_supported_mcp_file(mime_type, filename):
        return raw, mime_type, filename, f"[MCP returned an unsupported binary attachment type: {mime_type or 'unknown'}]"
    if _extension(filename) == ".chls":
        converted, error = _convert_charles_session(raw)
        if error:
            return raw, mime_type, filename, error
        # Charles XML embeds large base64 payloads; send its compact readable export.
        filename = f"{filename.rsplit('.', 1)[0]}.txt"
        return converted, "text/plain", filename, ""
    return raw, mime_type, filename, ""


def _looks_like_har(raw: bytes) -> bool:
    try:
        document = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    log = document.get("log") if isinstance(document, dict) else None
    return isinstance(log, dict) and isinstance(log.get("entries"), list)


def _convert_charles_session(raw: bytes) -> tuple[bytes, str]:
    """Convert a native Charles session to XML using Charles' supported CLI."""
    executable = os.environ.get("CHARLES_CLI_PATH") or shutil.which("charles")
    if not executable:
        return b"", (
            "[CHLS session could not be decoded: Charles CLI is not installed. "
            "Install Charles and expose its `charles` command, or export the session as XML/HAR.]"
        )
    try:
        with tempfile.TemporaryDirectory(prefix="chls-convert-") as directory:
            source = Path(directory) / "capture.chls"
            target = Path(directory) / "capture.xml"
            source.write_bytes(raw)
            result = subprocess.run(
                [executable, "convert", str(source), str(target)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            if result.returncode != 0 or not target.is_file():
                return b"", "[CHLS session could not be decoded by the Charles converter.]"
            if target.stat().st_size > _MAX_MCP_IMAGE_BYTES:
                return b"", "[Converted CHLS session omitted: XML exceeds the 10 MB attachment limit]"
            converted = target.read_bytes()
            if not converted:
                return b"", "[CHLS session conversion produced an empty XML document.]"
            return _compact_charles_xml(converted), ""
    except subprocess.TimeoutExpired:
        return b"", "[CHLS session conversion timed out after 20 seconds.]"
    except OSError as exc:
        logger.info("Charles session conversion failed (%s)", type(exc).__name__)
        return b"", "[CHLS session could not be converted; check the configured Charles CLI.]"


_CHARLES_MAX_BODY_CHARS = 2_000
_CHARLES_MAX_TOTAL_BODY_CHARS = 80_000
_HAR_MAX_BODY_CHARS = 3_000
_HAR_MAX_TOTAL_CHARS = 600_000
_HAR_INDEX_MAX_CHARS = 10_000
_HAR_IMPORTANT_HEADERS = {
    "content-type", "x-request-id", "x-correlation-id", "traceparent", "x-b3-traceid",
}

_PROTO_GENERIC_NAME_PARTS = {
    "api", "v1", "v2", "v3", "v4", "request", "response", "get", "fetch", "create", "update",
    "delete", "list", "read", "write", "post", "put", "patch",
}
_PROTO_METHOD_PARTS = {
    "GET": {"get", "fetch", "read", "list", "lookup", "query"},
    "POST": {"create", "start", "submit", "fetch", "query"},
    "PUT": {"update", "set", "replace"},
    "PATCH": {"update", "patch"},
    "DELETE": {"delete", "remove"},
}


def _proto_name_parts(value: str) -> set[str]:
    words = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|$)|\d+", value)
    normalized = set()
    for word in words:
        word = word.lower()
        if len(word) > 4 and word.endswith("ies"):
            word = word[:-3] + "y"
        elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        if word not in _PROTO_GENERIC_NAME_PARTS and not word.isdigit():
            normalized.add(word)
    return normalized


def _proto_route_segments(path: str) -> list[set[str]]:
    segments = []
    for segment in path.split("/"):
        segment = segment.strip()
        if not segment or segment.startswith(":") or segment.startswith("{"):
            continue
        if segment.isdigit() or re.fullmatch(r"[0-9a-fA-F-]{16,}", segment):
            continue
        parts = _proto_name_parts(segment)
        if parts:
            segments.append(parts)
    return segments


def _resolve_charles_proto_type(
    path: str,
    method: str,
    side: str,
    metadata: str,
    message_names: tuple[str, ...],
) -> tuple[str | None, tuple[str, ...]]:
    """Resolve a body type from explicit metadata or the newest schema catalog."""
    available = set(message_names)
    explicit = re.findall(r"(?:[A-Za-z_][\w.]*\.)+[A-Za-z_]\w*", metadata)
    for candidate in explicit:
        if candidate in available:
            return candidate, (candidate,)

    suffix = "Request" if side == "request" else "Response"
    route_segments = _proto_route_segments(path)
    route_parts = set().union(*route_segments) if route_segments else set()
    endpoint_parts = route_segments[-1] if route_segments else set()
    if not route_parts:
        return None, ()
    route_version = re.search(r"(?:^|/)v(\d+)(?:/|$)", path)

    candidates: list[tuple[int, str]] = []
    preferred_verbs = _PROTO_METHOD_PARTS.get(method.upper(), set())
    for name in message_names:
        if not name.endswith(suffix):
            continue
        type_parts = _proto_name_parts(name.rsplit(".", 1)[-1])
        shared = route_parts & type_parts
        if not shared:
            continue
        score = len(shared) * 10 + len(endpoint_parts & type_parts) * 5
        score -= len(type_parts - shared) * 3
        if side == "request" and preferred_verbs & type_parts:
            score += 2
        type_version = re.search(r"(?:^|\.)v(\d+)\.(?:request|response)\.", name)
        if route_version and type_version:
            score += 20 if route_version.group(1) == type_version.group(1) else -20
        candidates.append((score, name))
    if not candidates:
        return None, ()
    candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
    best_score = candidates[0][0]
    best = tuple(name for score, name in candidates if score == best_score)
    return (best[0], best) if len(best) == 1 else (None, best[:5])


def _decode_charles_proto_bodies(  # noqa: C901
    root: ET.Element,
) -> dict[tuple[int, str], str]:
    decoded: dict[tuple[int, str], str] = {}
    message_names = _charles_proto_message_names()
    for index, transaction in enumerate(root.findall("transaction")):
        path = transaction.get("path", "")
        method = transaction.get("method", "")
        for side in ("request", "response"):
            message = transaction.find(side)
            body = message.find("body") if message is not None else None
            if body is None or message is None:
                continue
            mime_type = str(message.get("mime-type", "")).lower()
            body_text = body.text or ""
            if not body_text or ("proto" not in mime_type and not body.get("encoding", "").lower().startswith("base64")):
                continue
            header_values = " ".join(
                " ".join((child.text or "") for child in header)
                for header in message.findall("headers/header")
            )
            message_name, alternatives = _resolve_charles_proto_type(
                urlsplit(path).path,
                method,
                side,
                f"{mime_type} {header_values}",
                message_names,
            )
            if not message_name:
                alternatives_text = ", ".join(alternatives)
                decoded[(index, side)] = (
                    "[Protobuf payload not decoded: schema type could not be resolved"
                    + (f"; possible types: {alternatives_text}" if alternatives_text else "")
                    + "]"
                )
                continue
            try:
                encoded_body = re.sub(r"\s+", "", body_text)
                is_base64 = body.get("encoding", "").lower().startswith("base64")
                if not is_base64 and "proto" in mime_type and len(encoded_body) % 4 == 0:
                    try:
                        base64.b64decode(encoded_body, validate=True)
                        is_base64 = True
                    except binascii.Error:
                        pass
                raw = (
                    base64.b64decode(encoded_body, validate=True)
                    if is_base64
                    else body_text.encode("latin-1")
                )
            except (binascii.Error, UnicodeEncodeError, ValueError):
                decoded[(index, side)] = f"[Protobuf body could not be decoded as {message_name}: invalid encoding]"
                continue
            if not raw or len(raw) > _MAX_MCP_IMAGE_BYTES:
                decoded[(index, side)] = f"[Protobuf body for {message_name} is empty or exceeds the size limit]"
                continue
            try:
                message_class = _charles_proto_message_class(message_name)
                decoded_message = message_class()
                decoded_message.ParseFromString(raw)
                decoded[(index, side)] = json_format.MessageToJson(
                    decoded_message,
                    preserving_proto_field_name=True,
                    descriptor_pool=_charles_proto_descriptor_pool(),
                    indent=2,
                )
            except (
                OSError,
                ValueError,
                DecodeError,
                json_format.ParseError,
                json_format.SerializeToJsonError,
            ) as exc:
                decoded[(index, side)] = f"[Protobuf decode failed for {message_name}: {type(exc).__name__}]"
    return decoded


@lru_cache(maxsize=1)
def _charles_proto_descriptor_pool() -> descriptor_pool.DescriptorPool:
    """Load descriptors generated from the newest numbered Hotstar Go modules."""
    descriptor_file = Path(__file__).with_name("proto_descriptor_set.bin")
    descriptor_set = descriptor_pb2.FileDescriptorSet.FromString(descriptor_file.read_bytes())
    pool = descriptor_pool.DescriptorPool()
    pending = list(descriptor_set.file)
    while pending:
        remaining = []
        progress = False
        for file_descriptor in pending:
            try:
                pool.AddSerializedFile(file_descriptor.SerializeToString())
                progress = True
            except (TypeError, ValueError):
                remaining.append(file_descriptor)
        if not progress:
            raise ValueError("Protobuf descriptor bundle has unresolved imports")
        pending = remaining
    return pool


@lru_cache(maxsize=1)
def _charles_proto_message_names() -> tuple[str, ...]:
    descriptor_file = Path(__file__).with_name("proto_descriptor_set.bin")
    descriptor_set = descriptor_pb2.FileDescriptorSet.FromString(descriptor_file.read_bytes())
    names = []

    def add_messages(messages, prefix: str) -> None:
        for message in messages:
            name = f"{prefix}.{message.name}" if prefix else message.name
            names.append(name)
            add_messages(message.nested_type, name)

    for file_descriptor in descriptor_set.file:
        add_messages(file_descriptor.message_type, file_descriptor.package)
    return tuple(names)


@lru_cache(maxsize=64)
def _charles_proto_message_class(message_name: str) -> type:
    message_descriptor = _charles_proto_descriptor_pool().FindMessageTypeByName(message_name)
    return message_factory.GetMessageClass(message_descriptor)


def _compact_charles_xml(raw: bytes) -> bytes:  # noqa: C901
    """Render Charles XML as bounded text with schema-resolved protobuf bodies."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return b"[Charles conversion produced invalid XML; session contents unavailable.]"

    decoded_responses = _decode_charles_proto_bodies(root)
    schema_manifest = Path(__file__).with_name("proto_descriptor_set.json")
    schema_versions = json.loads(schema_manifest.read_text()) if schema_manifest.is_file() else {}
    versions = ", ".join(f"{name} {version}" for name, version in sorted(schema_versions.items()))
    lines = [
        "Charles session summary",
        f"Protobuf payloads decoded using generated schemas: {versions or 'version metadata unavailable'}.",
    ]
    remaining_body_chars = _CHARLES_MAX_TOTAL_BODY_CHARS
    for index, transaction in enumerate(root.findall("transaction")):
        method = transaction.get("method", "?")
        host = transaction.get("host", "?")
        path = transaction.get("path", "?")
        query = transaction.get("query", "")
        if query and "?" not in path:
            path += f"?{query}"
        lines.append(
            f"\n[{index + 1}] {method} {host}{path} "
            f"transaction={transaction.get('status', '')}"
        )
        for side in ("request", "response"):
            message = transaction.find(side)
            if message is None:
                continue
            mime_type = message.get("mime-type", "")
            attrs = (
                [f"status={message.get('status')}"]
                if side == "response" and message.get("status")
                else []
            )
            if mime_type:
                attrs.append(f"mime={mime_type}")
            lines.append(f"  {side}" + (f" ({', '.join(attrs)})" if attrs else ""))
            headers = message.find("headers")
            if headers is not None:
                for header in headers.findall("header"):
                    fields = {
                        child.tag.lower(): (child.text or "") for child in header
                    }
                    name, value = fields.get("name", ""), fields.get("value", "")
                    if name:
                        lines.append(f"    {name}: {value}")
            body = message.find("body")
            if body is None:
                continue
            body_text = body.text or ""
            decoded_proto = decoded_responses.get((index, side))
            if decoded_proto:
                body_text = decoded_proto
                readable = True
            else:
                readable = (
                    not body.get("encoding", "").lower().startswith("base64")
                    and (
                        mime_type.startswith("text/")
                        or any(
                            token in mime_type.lower()
                            for token in ("json", "xml", "javascript")
                        )
                    )
                )
            if not readable:
                lines.append(
                    f"    body: [omitted opaque payload; mime={mime_type or 'unknown'}; "
                    f"encoded_chars={len(body_text)}]"
                )
                continue
            if remaining_body_chars <= 0:
                lines.append("    body: [omitted; readable-body budget reached]")
                continue
            excerpt = body_text[: min(_CHARLES_MAX_BODY_CHARS, remaining_body_chars)]
            remaining_body_chars -= len(excerpt)
            lines.append(f"    body ({len(body_text)} chars, excerpt): {excerpt}")
            if len(body_text) > len(excerpt):
                lines.append("    [body excerpt truncated]")
    return "\n".join(lines).encode("utf-8")


def _decode_mcp_attachment(data: str) -> tuple[bytes, str]:
    if len(data) > ((_MAX_MCP_IMAGE_BYTES + 2) // 3) * 4:
        return b"", "[MCP attachment omitted: encoded size exceeds the 10 MB limit]"
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return b"", "[MCP returned binary data that was not valid base64]"
    if not raw or len(raw) > _MAX_MCP_IMAGE_BYTES:
        return b"", f"[MCP attachment omitted: decoded size {len(raw)} bytes exceeds the 10 MB limit]"
    return raw, ""


def _normalize_mcp_image(raw: bytes, mime_type: str, filename: str) -> tuple[str, bytes, str]:
    try:
        normalized_mime, normalized = _prepare_image_for_model(raw, mime_type)
    except (ImportError, OSError, ValueError) as exc:
        logger.info("Could not normalize MCP image attachment (%s)", type(exc).__name__)
        label = filename or mime_type or "unknown image"
        return mime_type, raw, f"[MCP returned an image that could not be decoded: {label}]"
    if len(normalized) > _MAX_MCP_IMAGE_BYTES:
        return mime_type, raw, "[MCP attachment omitted: normalized image exceeds the 10 MB limit]"
    return normalized_mime, normalized, ""


def _image_filename(filename: str, mime_type: str) -> str:
    extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime_type)
    if not extension:
        return filename
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    return f"{stem}{extension}"


def _is_supported_mcp_file(mime_type: str, filename: str) -> bool:
    return mime_type in _SUPPORTED_MCP_FILE_TYPES or _extension(filename) in _SUPPORTED_MCP_FILE_EXTENSIONS


def _extension(filename: str) -> str:
    basename = filename.rsplit("/", 1)[-1]
    return f".{basename.rsplit('.', 1)[-1].lower()}" if "." in basename else ""


def _infer_attachment_mime(mime_type: str, filename: str) -> str:
    mime_type = mime_type.lower().split(";", 1)[0].strip()
    extension = _extension(filename)
    inferred = (
        _IMAGE_EXTENSION_MIME_TYPES.get(extension)
        or _TEXT_EXTENSION_MIME_TYPES.get(extension)
        or mimetypes.guess_type(filename)[0]
    )
    if not mime_type or mime_type == "application/octet-stream" or mime_type == "binary/octet-stream":
        return inferred or mime_type
    return mime_type


def _prepare_image_for_model(raw: bytes, mime_type: str) -> tuple[str, bytes]:
    """Validate raster bytes and normalize unsupported or animated images to PNG."""
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > 40_000_000:
                raise ValueError("image exceeds the 40-megapixel safety limit")
            image.load()
            actual_mime_type = _PIL_FORMAT_MIME_TYPES.get(image.format or "")
            if actual_mime_type and not getattr(image, "is_animated", False):
                return actual_mime_type, raw
            image = ImageOps.exif_transpose(image)
            if getattr(image, "is_animated", False):
                image.seek(0)
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA" if "transparency" in image.info else "RGB")
            output = io.BytesIO()
            image.save(output, format="PNG", optimize=True)
            return "image/png", output.getvalue()
    except (Image.DecompressionBombError, OSError) as exc:
        raise ValueError("image could not be safely decoded") from exc
