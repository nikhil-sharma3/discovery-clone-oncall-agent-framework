"""Bounded repository evidence backed by real MCP tools and request-local files."""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
from typing import Any

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef
from src.integrations.repository_cache import (
    APPROVED_REPOSITORIES,
    RepositoryCache,
    RepositoryCacheError,
    RepositoryFileNotFound,
)
from src.integrations.repository_diagnostics import repository_diagnostic
from src.llm.run_context import current_request_context

_ROLES = [
    "pcomp",
    "gql_router",
    "layout_service",
    "auth_services",
    "deployment",
    "launchdarkly",
    "atlassian",
    "coralogix",
    "core",
]
logger = logging.getLogger(__name__)
REPOSITORY_READ_MAX_LINES = 480
REPOSITORY_READ_MAX_CHARS = 28_000
REPOSITORY_READ_RECORD_MAX_CHARS = 30_000
_ERRORS = (
    "error:",
    "tool error",
    "mcp tool reported an error",
    "tool execution failed",
    "authentication required",
    "unauthorized",
    "unauthenticated",
)


def _diagnostic(stage, repo="", ref="", path="", *, reason="", fallback="", error_type=""):
    if not logger.isEnabledFor(logging.DEBUG):
        return
    event = {
        "event": "repository_diagnostic",
        "stage": stage,
        "repo": repository_diagnostic(repo),
        "ref": repository_diagnostic(ref),
        "path": repository_diagnostic(path),
        "reason": repository_diagnostic(str(reason)),
        "fallback": fallback,
        "error_type": error_type,
    }
    logger.debug("Repository evidence: %s", json.dumps(event))
    context = current_request_context.get(None)
    if context is not None:
        context.request_state.setdefault("trace", []).append(event)


def _provider_error(result):
    if result.lower().startswith(_ERRORS):
        return result
    try:
        data = json.loads(result)
    except (ValueError, TypeError):
        return ""
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])
    return ""


class FileRead(BaseModel):
    repo: str
    path: str
    ref: str = "HEAD"
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    pattern: str = Field(
        default="", description="Optional literal term; return matching lines with context instead of a blind range."
    )


class ReadFiles(BaseModel):
    files: list[FileRead] = Field(min_length=1, max_length=6)


class SearchCode(BaseModel):
    repo: str
    query: str = Field(min_length=1, max_length=200, description="Literal symbol or phrase, not regex or GitHub qualifiers.")
    path: str = Field(default="", description="Directory or file prefix; use wiki for repository LLM wiki pages.")
    ref: str = Field(
        default="HEAD",
        description="Default branch snapshot, or exact branch/tag/commit. Historical uncached commits need a full SHA.",
    )


class ListFiles(BaseModel):
    repo: str
    ref: str = "HEAD"
    path: str = Field(default="", description="Optional literal repository-relative directory prefix.")
    pattern: str = Field(
        default="",
        max_length=200,
        description="Optional filename glob against full relative paths, e.g. *config*.yaml or *.go.",
    )
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=100)


class DiffCode(BaseModel):
    repo: str
    base_ref: str = Field(description="Base cached commit SHA or branch/tag.")
    head_ref: str = "HEAD"
    path: str = Field(default="", description="Optional literal repository-relative file/directory to bound the diff.")


def _repo(value: str) -> str:
    value = value.removeprefix("https://").removeprefix("github.com/").strip("/")
    parts = value.split("/")
    if len(parts) == 1 and re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        return value
    if len(parts) == 2 and all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
        owner, repo = parts
        return repo if owner.lower() == "hotstar" else f"{owner}/{repo}"
    raise ValueError("Use a repository name or github.com/<owner>/<repository>.")


def _is_cached_repo(repo: str) -> bool:
    return "/" not in repo and repo in APPROVED_REPOSITORIES


def _repo_owner_and_name(repo: str) -> tuple[str, str]:
    parts = repo.split("/", 1)
    return (parts[0], parts[1]) if len(parts) == 2 else ("hotstar", repo)


def _file_text(raw: str) -> tuple[str, str]:
    match = re.match(r"successfully downloaded text file \(SHA: ([0-9a-f]+)\)\n", raw)
    if match:
        return raw[match.end() :], match.group(1)
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("type") == "file" and isinstance(data.get("content"), str):
            body = data["content"]
            if data.get("encoding") == "base64":
                body = base64.b64decode(body).decode("utf-8")
            return body, str(data.get("sha", ""))
    except (ValueError, UnicodeError):
        pass
    raise ValueError(
        "GitHub response was not a complete text file; do not treat a listing or truncated response as file evidence."
    )


def create_repository_tools(  # noqa: C901
    mcp_tools: list[ToolDef], repository_cache: RepositoryCache | None = None, *, github_reader=None, warm_revision=None
) -> list[ToolDef]:
    remote = {tool.name: tool for tool in mcp_tools}
    if (
        repository_cache is None
        and github_reader is None
        and not remote.get("github_get_file_contents")
        and not remote.get("sourcebot_read_file")
    ):
        return []

    def snapshot(repo: str, ref: str) -> str:
        if repository_cache is None:
            return ref
        state = current_request_context.get().request_state
        lock = state.setdefault("_repository_files_lock", threading.RLock())
        with lock:
            revisions = state.setdefault("_repository_revisions", {})
            key = (repo, ref)
            if key not in revisions:
                try:
                    revisions[key] = repository_cache.resolve(repo, ref)
                except RepositoryCacheError:
                    if warm_revision is None or not re.fullmatch(r"[0-9a-fA-F]{40}", ref):
                        raise
                    warm_revision(repo, ref, state)
                    revisions[key] = repository_cache.resolve(repo, ref)
            return revisions[key]

    def call(name: str, args: dict, *, file_summary: bool = False, allow_pat: bool = True) -> str:
        pat_error = None
        if allow_pat and github_reader is not None and name in {"github_get_file_contents", "github_search_code"}:
            try:
                result = (
                    github_reader.repository("get_file_contents", args)
                    if name == "github_get_file_contents"
                    else github_reader.search(args)
                )
                current_request_context.get().tool_calls_log.append(
                    {
                        "tool": name.replace("github_", "github_pat_", 1),
                        "input": args,
                        "output": (
                            f"PAT fetched full file ({len(result)} characters); selected code returned by repository reader."
                        )
                        if file_summary
                        else result,
                        "internal": True,
                    }
                )
                return result
            except Exception as error:
                pat_error = repository_diagnostic(str(error))
                current_request_context.get().tool_calls_log.append(
                    {
                        "tool": name.replace("github_", "github_pat_", 1),
                        "input": args,
                        "output": "Error: " + pat_error,
                        "internal": True,
                    }
                )
                _diagnostic(
                    "github_pat_failed",
                    args.get("repo", ""),
                    args.get("ref", "HEAD"),
                    args.get("path", ""),
                    reason=error,
                    fallback="github_mcp",
                    error_type=type(error).__name__,
                )
        tool = remote.get(name)
        repo = args.get("repo", "")
        if not repo:
            match = re.search(r"repo:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", args.get("query", ""))
            repo = match.group(1) if match else ""
        ref, path = args.get("sha", args.get("ref", "HEAD")), args.get("path", "")
        if tool is None:
            result = f"Error: {name} is unavailable"
        else:
            try:
                result = tool.invoke(args)
            except Exception as error:
                result = f"Error: {name} raised {type(error).__name__}: {repository_diagnostic(str(error))}"
        error = _provider_error(result)
        if error and pat_error:
            result = f"Error: PAT read failed: {pat_error}; GitHub MCP fallback failed: {error}"
            error = result
        if error:
            _diagnostic(name + ":failed", repo, ref, path, reason=error)
        ctx = current_request_context.get()
        summary = result
        if file_summary and not error:
            summary = (
                f"Fetched file through GitHub MCP ({len(result)} characters); full file cached privately. "
                "Selected content is returned by the repository evidence tools."
            )
        ctx.tool_calls_log.append({"tool": name, "input": args, "output": summary, "internal": True})
        return result

    def fetch_file(repo: str, path: str, ref: str) -> tuple[str, str]:
        state = current_request_context.get().request_state
        cache = state.setdefault("_repository_files", {})
        failures = state.setdefault("_repository_file_errors", {})
        lock = state.setdefault("_repository_files_lock", threading.RLock())
        key = (_repo(repo), path, ref)
        with lock:
            if key in cache:
                return cache[key]
            if key in failures:
                _diagnostic("cached_failure_reused", key[0], ref, path, reason=failures[key])
                if isinstance(failures[key], RepositoryFileNotFound):
                    raise failures[key]
                raise ValueError(f"Previously unavailable in this investigation: {failures[key]}")
            resolved_ref = ref
            if repository_cache is not None and _is_cached_repo(key[0]):
                try:
                    resolved_ref = snapshot(key[0], ref)
                    cache[key] = repository_cache.read_file(key[0], resolved_ref, path)
                    return cache[key]
                except RepositoryFileNotFound as error:
                    _diagnostic(
                        "cache_file_missing", key[0], resolved_ref, path, reason=error, error_type=type(error).__name__
                    )
                    failures[key] = error
                    raise
                except RepositoryCacheError as error:
                    _diagnostic(
                        "cache_read_failed",
                        key[0],
                        resolved_ref,
                        path,
                        reason=error,
                        fallback="github",
                        error_type=type(error).__name__,
                    )
                    # Keep the pinned revision on remote fallbacks as well.
                    pass
            else:
                reason = (
                    "Repository is outside the local cache registry"
                    if repository_cache is not None
                    else "Local cache is not configured"
                )
                _diagnostic("cache_unavailable", key[0], ref, path, reason=reason, fallback="github MCP")
            owner, repository = _repo_owner_and_name(key[0])
            args = {"owner": owner, "repo": repository, "path": path}
            if re.fullmatch("[0-9a-fA-F]{40}", resolved_ref):
                args["sha"] = resolved_ref
            elif resolved_ref != "HEAD":
                args["ref"] = resolved_ref
            raw = call(
                "github_get_file_contents",
                args,
                file_summary=True,
                allow_pat=_is_cached_repo(key[0]),
            )
            try:
                if error := _provider_error(raw):
                    raise ValueError(error[:400])
                cache[key] = _file_text(raw)
                _diagnostic("github_file_fallback", key[0], resolved_ref, path, reason="completed")
            except ValueError as error:
                _diagnostic(
                    "github_file_decode_failed",
                    key[0],
                    resolved_ref,
                    path,
                    reason=error,
                    fallback="sourcebot",
                    error_type=type(error).__name__,
                )
                failures[key] = str(error)
                raise
            return cache[key]

    def read_files(files: list[Any]) -> str:
        state = current_request_context.get().request_state
        cache = state.setdefault("_repository_files", {})
        results = []
        for value in files:
            item = FileRead.model_validate(value)
            repo = _repo(item.repo)
            key = (repo, item.path, item.ref)
            cached = key in cache
            try:
                body, sha = fetch_file(repo, item.path, item.ref)
            except RepositoryFileNotFound as error:
                results.append(f"{repo}/{item.path}: {error} No remote retry needed for a confirmed missing file.")
                continue
            except ValueError as error:
                fallback_ref = state.get("_repository_revisions", {}).get((repo, item.ref), item.ref)
                fallback = call(
                    "sourcebot_read_file",
                    {
                        "repo": f"github.com/{_repo_owner_and_name(repo)[0]}/{_repo_owner_and_name(repo)[1]}",
                        "path": item.path,
                        "ref": fallback_ref,
                        "offset": item.start_line,
                        "limit": min(
                            REPOSITORY_READ_MAX_LINES,
                            max(
                                1,
                                (item.end_line or item.start_line + REPOSITORY_READ_MAX_LINES - 1)
                                - item.start_line
                                + 1,
                            ),
                        ),
                    },
                )
                _diagnostic(
                    "sourcebot_file_fallback",
                    repo,
                    fallback_ref,
                    item.path,
                    reason="failed" if _provider_error(fallback) else "completed; partial evidence",
                )
                results.append(
                    f"{repo}/{item.path}: GitHub unavailable: {error}\nSourcebot fallback (partial):\n"
                    f"{fallback[:REPOSITORY_READ_MAX_CHARS]}"
                )
                continue
            lines = body.splitlines()
            line_truncated = False
            if item.pattern:
                matches = [i for i, line in enumerate(lines) if item.pattern.lower() in line.lower()]
                line_truncated = len(matches) > REPOSITORY_READ_MAX_LINES // 15
                matches = matches[: REPOSITORY_READ_MAX_LINES // 15]
                indices = sorted({j for i in matches for j in range(max(0, i - 5), min(len(lines), i + 9))})
            else:
                requested_end = item.end_line or item.start_line + REPOSITORY_READ_MAX_LINES
                line_truncated = requested_end - item.start_line > REPOSITORY_READ_MAX_LINES
                indices = list(
                    range(
                        item.start_line - 1,
                        min(len(lines), requested_end, item.start_line + REPOSITORY_READ_MAX_LINES),
                    )
                )
            selected = indices[:REPOSITORY_READ_MAX_LINES]
            line_truncated = line_truncated or len(indices) > REPOSITORY_READ_MAX_LINES
            excerpt_lines = []
            excerpt_chars = 0
            char_truncated = False
            for i in selected:
                rendered = f"{i + 1}: {lines[i]}"
                separator_chars = 1 if excerpt_lines else 0
                remaining = REPOSITORY_READ_MAX_CHARS - excerpt_chars - separator_chars
                if remaining <= 0:
                    char_truncated = True
                    break
                if len(rendered) > remaining:
                    marker = f" [line truncated at {remaining} characters]"
                    clipped_chars = max(0, remaining - len(marker))
                    excerpt_lines.append(rendered[:clipped_chars] + marker[: remaining - clipped_chars])
                    char_truncated = True
                    break
                excerpt_lines.append(rendered)
                excerpt_chars += separator_chars + len(rendered)
            excerpt = "\n".join(excerpt_lines)
            resolved_ref = state.get("_repository_revisions", {}).get((repo, item.ref), item.ref)
            owner, repository = _repo_owner_and_name(repo)
            results.append(
                f"Repo: {owner}/{repository}\nPath: {item.path}\nRef: {item.ref}; "
                f"resolved commit: {resolved_ref}; file SHA: {sha}; cached: {cached}\n"
                f"URL: https://github.com/{owner}/{repository}/blob/{resolved_ref}/{item.path}\n"
                f"File has {len(lines)} lines, fully cached for this investigation.\n{excerpt or 'No matching lines.'}\n"
                + (
                    "Excerpt shortened; refine pattern or request another range from cache."
                    if line_truncated or char_truncated
                    else ""
                )
            )
            results[-1] = results[-1][:REPOSITORY_READ_RECORD_MAX_CHARS]
        return "\n\n---\n\n".join(results)

    def search(repo: str, query: str, path: str = "", ref: str = "HEAD") -> str:
        repo = _repo(repo)
        query = query.strip()
        if not query:
            raise ValueError("Use a nonempty literal search term.")
        path = path.strip()
        while path.startswith("./"):
            path = path[2:]
        path = "" if path in {"", "."} else path.rstrip("/")
        if path and not re.fullmatch(r"[A-Za-z0-9_./-]+", path):
            raise ValueError("Use a repository-relative directory or file path.")
        state = current_request_context.get().request_state
        searches = state.setdefault("_repository_searches", {})
        search_key = (repo, query.casefold(), path, ref)
        if repository_cache is not None and _is_cached_repo(repo):
            if search_key in searches:
                return searches[search_key]
            try:
                commit = snapshot(repo, ref)
                result = repository_cache.search(repo, commit, query, path)
                searches[search_key] = result
                return result
            except RepositoryCacheError as error:
                pinned = ref != "HEAD" or (repo, ref) in state.get("_repository_revisions", {})
                _diagnostic(
                    "cache_search_failed",
                    repo,
                    ref,
                    path,
                    reason=error,
                    fallback="none; preserve pinned revision" if pinned else "github",
                    error_type=type(error).__name__,
                )
                if ref != "HEAD" or (repo, ref) in state.get("_repository_revisions", {}):
                    return (
                        "Error: Search unavailable for the pinned "
                        "revision; use repository_read_files at that "
                        "commit. GitHub search indexes the default "
                        "branch and cannot establish historical "
                        "matches."
                    )
        elif ref != "HEAD" and _is_cached_repo(repo):
            _diagnostic("cache_unavailable", repo, ref, path, reason="Revision-specific search requires the local cache")
            return (
                "Error: Revision-specific search requires the "
                "repository cache; use repository_read_files "
                "for exact revision reads."
            )
        if repository_cache is None:
            _diagnostic("cache_unavailable", repo, ref, path, reason="Local cache is not configured", fallback="github")
        # Current full-file evidence wins over either search index.
        cached_hits = []
        for (cached_repo, filename, cached_ref), (body, sha) in state.get("_repository_files", {}).items():
            if cached_repo != repo or cached_ref != ref or (path and not filename.startswith(path)):
                continue
            if not path.startswith("wiki") and (filename.startswith("wiki/") or "/wiki/" in filename):
                continue
            matches = [(i, line) for i, line in enumerate(body.splitlines(), 1) if query.casefold() in line.casefold()]
            if matches:
                cached_hits.append(
                    f"{filename} (cached file SHA {sha}, ref {ref}):\n" + "\n".join(f"{i}: {line}" for i, line in matches[:12])
                )
        if cached_hits:
            return (
                "Existing GitHub file evidence; zero new provider calls. Read these cached files for context.\n"
                + "\n\n".join(cached_hits)
            )[:7000]
        searches = state.setdefault("_repository_searches", {})
        key = search_key
        if key in searches:
            return searches[key]
        # Build the scope ourselves; never send path:. or rely on model qualifiers.
        owner, repository = _repo_owner_and_name(repo)
        q = f"{json.dumps(query, ensure_ascii=False)} repo:{owner}/{repository}"
        if path:
            q += " path:" + path
        # Retrieve a useful candidate set and preserve the provider's result
        # fields; the model can then select exact files for full reads.
        historical_external = ref != "HEAD" and not _is_cached_repo(repo)
        primary = (
            "GitHub code search indexes the default branch and cannot establish matches at the requested historical ref."
            if historical_external
            else call(
                "github_search_code",
                {"query": q, "perPage": 20},
                allow_pat=_is_cached_repo(repo),
            )
        )
        try:
            data = json.loads(primary)
            items = data.get("items", []) if isinstance(data, dict) else data
            usable = isinstance(items, list) and any(
                isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"] for item in items
            )
        except (ValueError, TypeError):
            usable = False
        if usable and not primary.lower().startswith(_ERRORS):
            result = (
                "GitHub search identified files:\n"
                + primary[:12000]
                + (
                    "\n[GitHub search output shortened; use the returned paths to read relevant files.]"
                    if len(primary) > 12000
                    else ""
                )
                + (
                    "\nUse repository_read_files to inspect them; "
                    "partial search results with usable paths do "
                    "not require another provider."
                )
            )
        elif remote.get("sourcebot_grep") is not None:
            _diagnostic(
                "github_search_fallback",
                repo,
                ref,
                path,
                reason=_provider_error(primary) or "No usable file paths; response is empty or not a file-hit list",
                fallback="sourcebot",
            )
            args = {"repo": f"github.com/{owner}/{repository}", "pattern": re.escape(query), "limit": 40}
            if path:
                args["path"] = path
            if historical_external:
                args["ref"] = ref
            fallback = call("sourcebot_grep", args)
            _diagnostic(
                "sourcebot_search_fallback", repo, ref, path, reason="failed" if _provider_error(fallback) else "completed"
            )
            result = (
                "GitHub search returned no usable paths; Sourcebot fallback executed.\n"
                + "GitHub:\n"
                + primary[:2000]
                + "\nSourcebot:\n"
                + fallback[:8000]
                + (
                    "\n[Sourcebot output shortened; read relevant matching files for full context.]"
                    if len(fallback) > 8000
                    else ""
                )
                + (
                    "\nRead discovered files with "
                    "repository_read_files. Do not repeat this "
                    "search; narrow the term/path for a different "
                    "question."
                )
            )
        else:
            result = (
                "GitHub search:\n"
                + primary[:6000]
                + "\nNo Sourcebot fallback is configured. Refine the search or read known files directly."
            )
        searches[key] = result
        return result

    from src.agents.tools.llm_wiki_context import create_wiki_context_tool

    def list_files(repo: str, ref: str = "HEAD", path: str = "", pattern: str = "", offset: int = 0, limit: int = 50) -> str:
        if repository_cache is None:
            return "Error: Local repository cache is unavailable. Use GitHub get_file_contents or Sourcebot glob/list_tree."
        repo = _repo(repo)
        if not _is_cached_repo(repo):
            return (
                "This repository is outside the local cache registry. Use read-only Sourcebot list_tree/glob "
                "or GitHub MCP repository/file tools for discovery; local cache and PAT are not used."
            )
        try:
            return json.dumps(repository_cache.list_files(repo, snapshot(repo, ref), path, pattern, offset, limit))
        except RepositoryCacheError as error:
            _diagnostic(
                "cache_list_failed", repo, ref, path, reason=error, fallback="remote readers", error_type=type(error).__name__
            )
            return f"Error: {error} Use remote repository readers for uncached revisions."

    def diff(repo: str, base_ref: str, head_ref: str = "HEAD", path: str = "") -> str:
        if repository_cache is None:
            return "Error: Local repository cache is unavailable. Use GitHub PR reads or Sourcebot get_diff."
        repo = _repo(repo)
        if not _is_cached_repo(repo):
            return (
                "This repository is outside the local cache registry. Use read-only Sourcebot get_diff "
                "or GitHub MCP pull request/commit tools; local cache and PAT are not used."
            )
        try:
            return repository_cache.diff(repo, snapshot(repo, base_ref), snapshot(repo, head_ref), path)
        except RepositoryCacheError as error:
            _diagnostic(
                "cache_diff_failed",
                repo,
                head_ref,
                path,
                reason=error,
                fallback="remote diff readers",
                error_type=type(error).__name__,
            )
            return f"Error: {error} Use remote PR/diff readers for uncached revisions; no local fetch is performed."

    return [
        create_wiki_context_tool(fetch_file),
        ToolDef(
            name="repository_read_files",
            description=(
                "Preferred code/wiki reader. Batch up to six "
                "paths. For team repositories uses shared local Git objects first, "
                "then GitHub PAT and read-only MCP fallback. For other explicitly named repositories, "
                "use GitHub MCP/Sourcebot only; never local cache or PAT. HEAD "
                "pins the default-branch commit per "
                "investigation; historical refs never switch "
                "a shared checkout. Returns up to 480 selected lines and 28,000 excerpt characters per file, "
                "with numbered excerpts "
                "and immutable commit URLs. Ranges reuse "
                "full-file request cache."
            ),
            args_schema=ReadFiles,
            func=read_files,
            agent_roles=_ROLES,
        ),
        ToolDef(
            name="repository_search",
            description=(
                "Preferred literal code/wiki search. Team repository lists guide the first search, "
                "and shared local Git objects are used only for configured team repositories. "
                "For other explicitly named repositories use read-only GitHub MCP/Sourcebot only. "
                "Uses shared local Git objects at the "
                "investigation-pinned commit; no network "
                "search when cached. Accepts ref for "
                "cached branches or historical revisions. GitHub then Sourcebot "
                "fallback when the selected revision is "
                "unavailable. Returns bounded matching "
                "lines/paths; batch-read relevant files next."
            ),
            args_schema=SearchCode,
            func=search,
            agent_roles=_ROLES,
        ),
        ToolDef(
            name="repository_list_files",
            description=(
                "Read-only local file discovery at a pinned "
                "commit. Supports literal directory scope, "
                "filename glob and pagination (up to 100 "
                "paths). Use when filenames are unknown; "
                "prefer search/exact reads when paths are "
                "known. No checkout, shell, or fetch."
            ),
            args_schema=ListFiles,
            func=list_files,
            agent_roles=_ROLES,
        ),
        ToolDef(
            name="repository_diff",
            description=(
                "Read-only bounded diff between two cached "
                "revisions, optionally scoped to a "
                "file/directory. Disables external diff and "
                "text-conversion commands. Uses immutable Git "
                "objects without checkout, writes, or fetch. "
                "Use remote PR/diff readers when a revision "
                "is uncached."
            ),
            args_schema=DiffCode,
            func=diff,
            agent_roles=_ROLES,
        ),
    ]
