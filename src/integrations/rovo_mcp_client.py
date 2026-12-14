from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from src.agents.tools.secret_scratchpad import (
    redact_known_secrets,
    redact_sensitive_tree,
    redact_text_secrets,
)
from src.config import RovoMcpConfig
from src.integrations.read_only_mcp_client import (
    _render_result,
    _resolve_linked_resources,
    is_read_only_tool_name,
)
from src.integrations.rovo_mcp_payload import extract_cloud_uuid, extract_text
from src.llm.async_runner import run_async
from src.llm.evidence_compaction import store_evidence
from src.llm.run_context import current_request_context
from src.services.metrics import call_mcp, mcp_connection

logger = logging.getLogger(__name__)

SERVER_JIRA = "jira"
SERVER_CONFLUENCE = "confluence"

_DEFAULT_SITE = "hotstar.atlassian.net"
_CALL_TIMEOUT_SECONDS = 60
_MAX_DISCOVERED_RESULT_CHARS = 30_000
_MCP_CONTENT_REF_RE = re.compile(r"\n\[mcp-content-for-model:[a-f0-9]{24}\]")

_CAPABILITY_SUFFIX = {
    "search": "searchAtlassian",
    "jira": "searchJiraIssuesUsingJql",
    "confluence": "searchConfluenceUsingCql",
    "fetch": "fetchAtlassian",
    "resources": "getAccessibleAtlassianResources",
}


@dataclass
class RovoResult:
    sources: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


class RovoMcpClient:
    def __init__(self, config: RovoMcpConfig):
        endpoints = {
            SERVER_JIRA: (config.base_url, config.api_key),
            SERVER_CONFLUENCE: (
                config.confluence_base_url,
                config.confluence_api_key,
            ),
        }
        endpoints = {server: value for server, value in endpoints.items() if all(value)}
        if not endpoints:
            raise ValueError("At least one complete Rovo MCP endpoint is required")

        self._cloud_uuid: str | None = None
        self._servers: dict[str, ClientSession] = {}
        self._tools: dict[str, dict[str, str]] = {}
        self._available_tools: dict[str, dict[str, Any]] = {}
        self._closed = False
        self._shutdown: asyncio.Event
        self._manager_tasks: list[asyncio.Task[None]]
        run_async(self._start_servers(endpoints))

        atexit.register(self.close)

    @property
    def cloud_id(self) -> str:
        return self._cloud_uuid or _DEFAULT_SITE

    @property
    def discovered_read_tools(self) -> dict[tuple[str, str], Any]:
        discovered: dict[tuple[str, str], Any] = {}
        for server, server_tools in self._available_tools.items():
            reserved = set(self._tools.get(server, {}).values())
            for remote_name, tool in server_tools.items():
                if remote_name in reserved:
                    continue
                if is_read_only_tool_name(
                    remote_name, server, getattr(tool, "annotations", None)
                ):
                    discovered[(server, remote_name)] = tool
        return discovered

    def call_discovered_tool(
        self, server: str, remote_name: str, arguments: dict[str, Any]
    ) -> str:
        if (server, remote_name) not in self.discovered_read_tools:
            return f"Error: Rovo MCP tool {remote_name!r} is not an approved read-only tool"
        result_server, text, error = run_async(
            self._call_tool(
                server,
                remote_name,
                {"cloudId": self.cloud_id, **arguments},
            )
        )
        if error:
            return f"Error: Rovo {result_server} MCP call failed"
        refs = _MCP_CONTENT_REF_RE.findall(text)
        text = _MCP_CONTENT_REF_RE.sub("", text).strip()
        if len(text) > _MAX_DISCOVERED_RESULT_CHARS:
            evidence_note = ""
            context = current_request_context.get(None)
            if context is not None and len(text) <= 2_000_000:
                state = context.request_state
                prefix = f"rovo.{server}.{remote_name}"
                content_type = "text"
                if text.lstrip().startswith(("{", "[")):
                    try:
                        parsed = json.loads(text)
                    except (TypeError, ValueError):
                        parsed = None
                    if isinstance(parsed, (dict, list)):
                        content_type = "json"
                        tokenized = redact_sensitive_tree(parsed, state, prefix)
                        serialized = json.dumps(
                            tokenized,
                            ensure_ascii=False,
                            default=str,
                            separators=(",", ":"),
                        )
                        safe_full = redact_text_secrets(serialized, state, prefix)
                    else:
                        safe_full = redact_text_secrets(text, state, prefix)
                else:
                    safe_full = redact_text_secrets(text, state, prefix)
                rovo_eid = (
                    f"rovo:{server}:"
                    + hashlib.sha256(
                        safe_full.encode("utf-8", errors="replace")
                    ).hexdigest()[:12]
                )
                stored_eid = store_evidence(
                    state,
                    rovo_eid,
                    safe_full,
                    source_tool=f"rovo_{server}_{remote_name}",
                    summary=(
                        f"Full Rovo {server} {remote_name} response "
                        f"({len(safe_full):,} chars)"
                    ),
                    content_type=content_type,
                )
                if stored_eid:
                    evidence_note = (
                        f" Full response stored as evidence_id={stored_eid}; "
                        "use read_investigation_evidence, process_investigation_evidence, "
                        "or run_local_python."
                    )
            return (
                text[:_MAX_DISCOVERED_RESULT_CHARS]
                + "\n[Atlassian MCP result shortened at 30000 characters; use focused issue/page reads "
                f"or tool pagination for more.{evidence_note}]" + "".join(refs)
            )
        return text + "".join(refs)

    async def _start_servers(self, endpoints: dict[str, tuple[str, str]]) -> None:
        self._shutdown = asyncio.Event()
        ready = {server: asyncio.Event() for server in endpoints}
        self._manager_tasks = [
            asyncio.create_task(
                self._manage_server(server, url, api_key, ready[server]),
                name=f"rovo-mcp-{server}",
            )
            for server, (url, api_key) in endpoints.items()
        ]
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in ready.values())),
                timeout=30,
            )
        except TimeoutError:
            for server, event in ready.items():
                if not event.is_set():
                    logger.error("[rovo_mcp] %s connection timed out", server)

    async def _manage_server(
        self, server: str, base_url: str, api_key: str, ready: asyncio.Event
    ) -> None:
        try:
            async with streamablehttp_client(
                url=base_url,
                headers={"x-bf-vk": api_key},
            ) as (read_stream, write_stream, _):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()

                    tools_response = await session.list_tools()
                    available_tools = list(tools_response.tools)
                    available = [tool.name for tool in available_tools]
                    capabilities = {
                        capability: tool_name
                        for capability, suffix in _CAPABILITY_SUFFIX.items()
                        if (tool_name := _resolve_tool_name(available, suffix))
                    }
                    mcp_connection("rovo_" + server, True, len(available_tools))
                    self._servers[server] = session
                    self._tools[server] = capabilities
                    self._available_tools[server] = {
                        tool.name: tool for tool in available_tools
                    }

                    logger.info(
                        "[rovo_mcp] %s connected capabilities=%s",
                        server,
                        sorted(capabilities),
                    )
                    if self._cloud_uuid is None and "resources" in capabilities:
                        await self._resolve_cloud_uuid(server)
                    ready.set()
                    await self._shutdown.wait()
        except Exception as exc:
            logger.error("[rovo_mcp] %s connection failed: %s", server, exc)
        finally:
            mcp_connection("rovo_" + server, False)
            self._servers.pop(server, None)
            self._tools.pop(server, None)
            self._available_tools.pop(server, None)
            ready.set()

    async def _resolve_cloud_uuid(self, server: str) -> None:
        try:
            session = self._servers[server]
            result = await call_mcp(
                session, self._tools[server]["resources"], {}, provider="rovo_" + server
            )
            cloud_uuid = extract_cloud_uuid(extract_text(result), site=_DEFAULT_SITE)
            if cloud_uuid:
                self._cloud_uuid = cloud_uuid
                logger.info("[rovo_mcp] resolved cloud UUID=%s", cloud_uuid)
        except Exception as exc:
            logger.warning("[rovo_mcp] could not resolve cloud UUID: %s", exc)

    def search_atlassian(self, query: str) -> RovoResult:
        servers = [
            server
            for server in (SERVER_JIRA, SERVER_CONFLUENCE)
            if "search" in self._tools.get(server, {})
        ]
        primary = self._run_capability(
            "search",
            {"query": query},
            server=servers[0] if servers else None,
            label="Atlassian search",
        )
        if primary.sources or len(servers) < 2:
            return primary

        fallback = self._run_capability(
            "search",
            {"query": query},
            server=servers[1],
            label="Atlassian search",
        )
        return RovoResult(
            sources=fallback.sources,
            errors={**primary.errors, **fallback.errors},
        )

    def search_jira(self, jql: str) -> RovoResult:
        return self._run_capability(
            "jira",
            {
                "jql": jql,
                "maxResults": 20,
                "responseContentFormat": "markdown",
            },
            server=SERVER_JIRA,
        )

    def search_confluence(self, cql: str) -> RovoResult:
        return self._run_capability(
            "confluence", {"cql": cql, "limit": 20}, server=SERVER_CONFLUENCE
        )

    def fetch_confluence(self, page_id: str) -> RovoResult:
        page_id = str(page_id).strip()
        if not page_id.isdigit():
            return RovoResult(errors={SERVER_CONFLUENCE: "invalid page id"})
        return self._run_capability(
            "fetch",
            {"id": f"ari:cloud:confluence:{self.cloud_id}:page/{page_id}"},
            server=SERVER_CONFLUENCE,
        )

    def _run_capability(
        self,
        capability: str,
        args: dict[str, Any],
        *,
        server: str | None = None,
        label: str | None = None,
    ) -> RovoResult:
        if self._closed:
            return RovoResult(errors={"rovo": "client is closed"})
        return run_async(
            self._call_capability(capability, args, server=server, label=label)
        )

    async def _call_capability(
        self,
        capability: str,
        args: dict[str, Any],
        *,
        server: str | None,
        label: str | None,
    ) -> RovoResult:
        servers = {server: self._tools.get(server, {})} if server else self._tools
        args = {"cloudId": self.cloud_id, **args}
        requests = {
            name: (tools[capability], args)
            for name, tools in servers.items()
            if capability in tools
        }
        if not requests:
            return RovoResult(
                errors={server or "rovo": f"{label or capability} is unavailable"}
            )
        return await self._call_many(requests)

    async def _call_many(
        self, requests: dict[str, tuple[str, dict[str, Any]]]
    ) -> RovoResult:
        results = await asyncio.gather(
            *(
                self._call_tool(server, tool_name, args)
                for server, (tool_name, args) in requests.items()
            )
        )
        return RovoResult(
            sources={server: text for server, text, _ in results if text},
            errors={server: error for server, _, error in results if error},
        )

    async def _call_tool(
        self, server: str, tool_name: str, args: dict[str, Any]
    ) -> tuple[str, str, str]:
        session = self._servers.get(server)
        if session is None:
            return server, "", "session is unavailable"

        try:
            result = await asyncio.wait_for(
                call_mcp(
                    session,
                    tool_name,
                    args,
                    provider="rovo_" + server,
                    timeout=_CALL_TIMEOUT_SECONDS - 1,
                ),
                timeout=_CALL_TIMEOUT_SECONDS,
            )
            context = current_request_context.get(None)
            content_store = (
                context.request_state.setdefault("_mcp_content_outputs", {})
                if context is not None
                else None
            )
            result = await _resolve_linked_resources(session, result)
            text = _render_result(result, content_store=content_store).strip()
            return (server, text, "" if text else "empty response")
        except Exception as exc:
            logger.warning(
                "[rovo_mcp] %s call failed tool=%s: %s", server, tool_name, exc
            )
            return server, "", f"{type(exc).__name__}: request failed"

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            run_async(self._close_servers())
        except Exception as exc:
            logger.debug("[rovo_mcp] shutdown cleanup failed: %s", exc)

    async def _close_servers(self) -> None:
        self._shutdown.set()
        try:
            await asyncio.wait_for(asyncio.gather(*self._manager_tasks), timeout=10)
        except TimeoutError:
            logger.debug("[rovo_mcp] session shutdown timed out")


def _resolve_tool_name(tool_names: list[str], suffix: str) -> str | None:
    if suffix in tool_names:
        return suffix
    matches = sorted(name for name in tool_names if name.endswith(f"-{suffix}"))
    return matches[0] if matches else None
