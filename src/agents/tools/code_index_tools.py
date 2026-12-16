"""AST-backed code search, exact symbol slicing, and passive GitHub MCP ingestion."""

from __future__ import annotations

import base64
import json
import logging
from typing import Any

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef
from src.integrations.repository_cache import APPROVED_REPOSITORIES, RepositoryCache
from src.services.code_index.repository import CodeIndexRepository, normalize_repo_name

logger = logging.getLogger(__name__)

_DEFAULT_CODE_INDEX_REPO: CodeIndexRepository | None = None


def set_default_code_index_repo(repo: CodeIndexRepository | None) -> None:
    """Register the process-wide CodeIndexRepository for passive GitHub MCP ingestion."""
    global _DEFAULT_CODE_INDEX_REPO
    _DEFAULT_CODE_INDEX_REPO = repo


def get_default_code_index_repo() -> CodeIndexRepository | None:
    return _DEFAULT_CODE_INDEX_REPO


class CodeSymbolSearchInput(BaseModel):
    query: str = Field(
        ...,
        description="Symbol name, qualified name, or signature substring (e.g. 'ValidateToken', 'AuthService').",
    )
    repo: str = Field(
        default="",
        description=(
            "Optional owner/repo or Hotstar repo slug (e.g. "
            "'hotstar/um-token-validator'). Empty searches all indexed repos "
            "(local + GitHub MCP)."
        ),
    )
    kind: str = Field(
        default="",
        description="Optional symbol kind filter: function, method, struct, interface, class, type, service, rpc, message.",
    )
    ref: str = Field(
        default="",
        description="Optional commit SHA or ref. Defaults to the newest indexed revision.",
    )
    limit: int = Field(default=20, ge=1, le=50)


class CodeReadSymbolInput(BaseModel):
    repo: str = Field(
        ...,
        description="Repository identifier (owner/repo or Hotstar slug), local or previously fetched via GitHub MCP.",
    )
    symbol_name: str = Field(
        ...,
        description="Exact symbol name or qualified_name returned by code_symbol_search.",
    )
    path: str = Field(
        default="",
        description="Optional repository-relative file path to disambiguate identically named symbols.",
    )
    ref: str = Field(
        default="",
        description="Optional commit SHA or ref. Defaults to the newest indexed revision.",
    )
    context_lines: int = Field(
        default=3,
        ge=0,
        le=20,
        description="Extra surrounding lines above and below the symbol span.",
    )


class CodeFindCallersInput(BaseModel):
    symbol_name: str = Field(
        ...,
        description="Function or method name to find call sites for (e.g. 'Validate', 'CheckToken').",
    )
    repo: str = Field(
        default="",
        description="Optional owner/repo or Hotstar slug. Empty searches all indexed repos.",
    )
    ref: str = Field(default="", description="Optional commit SHA or ref.")
    limit: int = Field(default=25, ge=1, le=50)


def _read_source_for_symbol(
    cache: RepositoryCache | None,
    index_repo: CodeIndexRepository,
    *,
    repo: str,
    commit_sha: str,
    file_path: str,
    blob_sha: str,
) -> str | None:
    """Read source text from local RepositoryCache if present, else from Postgres remote blob cache."""
    normalized = normalize_repo_name(repo)
    slug = normalized.removeprefix("hotstar/")
    if (
        cache is not None
        and normalized.startswith("hotstar/")
        and slug in APPROVED_REPOSITORIES
    ):
        try:
            text, _ = cache.read_file(slug, commit_sha, file_path)
            return text
        except (OSError, ValueError):
            pass
    return index_repo.read_remote_blob(normalized, blob_sha)


def create_code_index_tools(
    index_repo: CodeIndexRepository,
    cache: RepositoryCache | None = None,
) -> list[ToolDef]:
    """Create token-efficient AST symbol search, slicing, and caller tools."""

    def symbol_search(
        query: str,
        repo: str = "",
        kind: str = "",
        ref: str = "",
        limit: int = 20,
    ) -> str:
        matches = index_repo.search_symbols(
            query,
            repo=repo or None,
            commit=ref or None,
            kind=kind or None,
            limit=limit,
        )
        return json.dumps(
            {
                "query": query,
                "count": len(matches),
                "symbols": [
                    {
                        "repo": m["repo"],
                        "commit": m["commit_sha"],
                        "path": m["file_path"],
                        "name": m["name"],
                        "qualified_name": m["qualified_name"],
                        "kind": m["kind"],
                        "signature": m["signature"],
                        "doc": m["doc"],
                        "lines": f"{m['start_line']}-{m['end_line']}",
                        "language": m["language"],
                    }
                    for m in matches
                ],
            },
            ensure_ascii=False,
        )

    def read_symbol(
        repo: str,
        symbol_name: str,
        path: str = "",
        ref: str = "",
        context_lines: int = 3,
    ) -> str:
        matches = index_repo.search_symbols(
            symbol_name,
            repo=repo,
            commit=ref or None,
            limit=15,
        )
        if path:
            folded = path.strip().lstrip("/").casefold()
            matches = [m for m in matches if m["file_path"].casefold() == folded]
        exact = [
            m
            for m in matches
            if m["qualified_name"].casefold() == symbol_name.strip().casefold()
            or m["name"].casefold() == symbol_name.strip().casefold()
        ]
        selected = (exact or matches)[:1]
        if not selected:
            return json.dumps(
                {
                    "error": f"Symbol {symbol_name!r} not found in indexed commits for {normalize_repo_name(repo)}.",
                    "hint": "Call repository_read_files or github_get_file_contents to inspect and auto-index the file.",
                }
            )
        hit = selected[0]
        source = _read_source_for_symbol(
            cache,
            index_repo,
            repo=hit["repo"],
            commit_sha=hit["commit_sha"],
            file_path=hit["file_path"],
            blob_sha=hit["blob_sha"],
        )
        if source is None:
            return json.dumps(
                {
                    "error": "Symbol metadata exists, but source text is not cached locally.",
                    "repo": hit["repo"],
                    "commit": hit["commit_sha"],
                    "path": hit["file_path"],
                    "lines": f"{hit['start_line']}-{hit['end_line']}",
                }
            )
        lines = source.splitlines()
        start = max(1, int(hit["start_line"]) - context_lines)
        end = min(len(lines), int(hit["end_line"]) + context_lines)
        snippet = "\n".join(
            f"{line_no}: {lines[line_no - 1]}" for line_no in range(start, end + 1)
        )
        return json.dumps(
            {
                "repo": hit["repo"],
                "commit": hit["commit_sha"],
                "path": hit["file_path"],
                "symbol": hit["qualified_name"],
                "kind": hit["kind"],
                "lines": f"{start}-{end}",
                "content": snippet[:16_000],
                "truncated": len(snippet) > 16_000,
            },
            ensure_ascii=False,
        )

    def find_callers(
        symbol_name: str,
        repo: str = "",
        ref: str = "",
        limit: int = 25,
    ) -> str:
        callers = index_repo.find_callers(
            symbol_name,
            repo=repo or None,
            commit=ref or None,
            limit=limit,
        )
        return json.dumps(
            {
                "symbol": symbol_name,
                "count": len(callers),
                "callers": callers,
            },
            ensure_ascii=False,
        )

    return [
        ToolDef(
            name="code_symbol_search",
            description=(
                "Search AST-indexed symbols (functions, methods, structs, interfaces, classes, protobuf RPCs/messages) "
                "across local cached repositories AND any external repositories previously read via GitHub MCP. "
                "Use before repository_read_files to locate exact file paths and line ranges with minimal tokens."
            ),
            args_schema=CodeSymbolSearchInput,
            func=symbol_search,
            shared_read=True,
        ),
        ToolDef(
            name="code_read_symbol",
            description=(
                "Read ONLY the exact AST line span of a symbol (function/method/struct/class) from local cache or "
                "cached GitHub MCP blobs instead of loading an entire source file."
            ),
            args_schema=CodeReadSymbolInput,
            func=read_symbol,
            shared_read=True,
        ),
        ToolDef(
            name="code_find_callers",
            description=(
                "Find AST-indexed call sites and enclosing caller functions for a symbol across local and "
                "GitHub MCP-indexed repositories."
            ),
            args_schema=CodeFindCallersInput,
            func=find_callers,
            shared_read=True,
        ),
    ]


def ingest_github_mcp_tool_output(
    index_repo: CodeIndexRepository | None,
    tool_name: str,
    arguments: dict[str, Any],
    output_text: str,
) -> dict[str, Any] | None:
    """Passive hook for tool_call_runtime: index any file returned by a GitHub MCP read tool.

    Works for ANY repository (public or private, outside APPROVED_REPOSITORIES) whenever
    an agent calls ``github_get_file_contents`` / ``github_read`` / similar file readers.
    """
    if index_repo is None or not output_text:
        return None
    name_lower = str(tool_name or "").casefold()
    if "github" not in name_lower or not any(
        token in name_lower
        for token in ("file_contents", "get_file", "read_file", "github_read")
    ):
        return None

    owner = str(arguments.get("owner") or "").strip()
    repo_arg = str(
        arguments.get("repo")
        or arguments.get("repository")
        or arguments.get("repository_name")
        or ""
    ).strip()
    file_path = str(arguments.get("path") or arguments.get("file_path") or "").strip()
    ref = str(
        arguments.get("ref")
        or arguments.get("branch")
        or arguments.get("sha")
        or "HEAD"
    ).strip()

    if not repo_arg:
        return None
    full_repo = f"{owner}/{repo_arg}" if owner and "/" not in repo_arg else repo_arg

    content = ""
    blob_sha: str | None = None
    stripped = output_text.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            if payload.get("type") == "dir" or isinstance(payload.get("entries"), list):
                return None
            file_path = file_path or str(payload.get("path") or "").strip()
            blob_sha = str(payload.get("sha") or "").strip() or None
            raw_content = payload.get("content")
            if isinstance(raw_content, str):
                if payload.get("encoding") == "base64":
                    try:
                        content = base64.b64decode(raw_content).decode(
                            "utf-8", errors="replace"
                        )
                    except Exception:
                        content = ""
                else:
                    content = raw_content
    else:
        content = output_text

    if not file_path or not content:
        return None

    try:
        return index_repo.ingest_remote_file(
            repo=full_repo,
            file_path=file_path,
            content=content,
            ref=ref,
            blob_sha=blob_sha,
            source_kind="github_mcp",
        )
    except Exception as exc:
        logger.debug(
            "[code_index] passive GitHub MCP ingest skipped repo=%s path=%s: %s",
            full_repo,
            file_path,
            exc,
        )
        return None
