"""Read the org LLM Wiki routing contract without scanning an entire wiki."""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
from typing import Callable

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef


class WikiContextInput(BaseModel):
    repo: str
    task: str = Field(min_length=1)
    ref: str = "HEAD"
    paths: list[str] = Field(default_factory=list, max_length=12)
    symbols: list[str] = Field(default_factory=list, max_length=12)
    localized: bool = Field(
        default=False,
        description=(
            "True for a narrow task with an already-known "
            "exact code path or symbol. Skips wiki with "
            "zero remote calls. False for architecture, "
            "contracts, cross-service behavior or unclear "
            "ownership."
        ),
    )


def resolve_page(router: str, target: str) -> str:
    if (
        not isinstance(target, str)
        or not target
        or target.startswith("/")
        or "://" in target
    ):
        raise ValueError("Invalid wiki reference")
    path = posixpath.normpath(
        target
        if target.startswith("wiki/")
        else posixpath.join(posixpath.dirname(router), target)
    )
    if path.startswith("../") or not (path.startswith("wiki/") or "/wiki/" in path):
        raise ValueError("Reference escapes repository wiki documentation")
    return path


def _routing_text(text: str) -> str:
    # Normalize a small, explicit vocabulary; do not use substring matching
    # (for example, "config" must not match "reconfigure" accidentally).
    aliases = {
        "configuration": "config",
        "configurations": "config",
        "configs": "config",
        "flags": "flag",
        "enricher": "enrichment",
        "enrichers": "enrichment",
    }
    return re.sub(
        r"[a-z]+",
        lambda match: aliases.get(match.group(), match.group()),
        text.casefold(),
    )


def matching_routes(
    router: dict, task: str, paths: list[str], symbols: list[str]
) -> list[dict]:
    scored = []
    text = _routing_text(task)
    for route in router.get("routes", []):
        if not isinstance(route, dict) or not isinstance(route.get("read"), list):
            continue
        match = route.get("match") or {}
        if not isinstance(match, dict):
            continue
        keywords = match.get("keywords") or []
        patterns = match.get("paths") or []
        names = match.get("symbols") or []
        score = sum(
            2
            for word in keywords
            if isinstance(word, str)
            and word
            and re.search(r"(?<!\w)" + re.escape(_routing_text(word)) + r"(?!\w)", text)
        )
        score += sum(
            3
            for pattern in patterns
            if isinstance(pattern, str)
            and any(fnmatch.fnmatchcase(path, pattern) for path in paths)
        )
        score += sum(
            4
            for name in names
            if isinstance(name, str)
            and (
                name in symbols
                or re.search(r"(?<!\w)" + re.escape(name.casefold()) + r"(?!\w)", text)
            )
        )
        if score and route.get("coverage") not in ("none", "missing"):
            scored.append((score, route))
    return [route for _, route in sorted(scored, key=lambda value: -value[0])[:3]]


def create_wiki_context_tool(  # noqa: C901
    fetch_file: Callable[[str, str, str], tuple[str, str]],
) -> ToolDef:  # noqa: C901
    def wiki_context(
        repo: str,
        task: str,
        ref: str = "HEAD",
        paths: list[str] | None = None,
        symbols: list[str] | None = None,
        localized: bool = False,
    ) -> str:
        repo = (
            repo.removeprefix("https://")
            .removeprefix("github.com/")
            .removeprefix("hotstar/")
            .strip("/")
        )
        paths, symbols = paths or [], symbols or []

        def skipped(reason: str) -> str:
            return json.dumps(
                {
                    "status": "skipped",
                    "reason": reason,
                    "next": (
                        "Inspect the known source or use scoped "
                        "repository_search. Do not scan the wiki or "
                        "repeatedly retry missing routing metadata."
                    ),
                }
            )

        if localized and (paths or symbols):
            return skipped(
                "Localized task with a known code path/symbol; wiki retrieval would add unnecessary work."
            )
        visited, selected, warnings, routing = set(), [], [], []
        unit_scopes: set[str] = set()

        def walk(router_path: str, depth: int = 0):
            if router_path in visited or len(visited) >= 4 or depth > 1:
                return
            visited.add(router_path)
            try:
                body, _ = fetch_file(repo, router_path, ref)
                router = json.loads(body)
                if not isinstance(router, dict) or router.get("version") not in (1, 2):
                    raise ValueError("Unsupported router schema")
                routes = matching_routes(router, task, paths, symbols)
            except (ValueError, TypeError) as error:
                warnings.append(
                    f"{router_path}: unavailable or invalid ({str(error)[:180]})"
                )
                return
            routing.append(
                {
                    "path": router_path,
                    "matched_routes": [r.get("name", "") for r in routes],
                }
            )
            registry = {}
            if router.get("layout") == "monorepo":
                for unit in router.get("units", []):
                    if isinstance(unit, dict) and unit.get("router"):
                        try:
                            registry[resolve_page(router_path, unit["router"])] = str(
                                unit.get("id", "")
                            )
                        except ValueError:
                            continue
            for route in routes:
                for target in route["read"]:
                    if len(selected) >= 3:
                        return
                    try:
                        page = resolve_page(router_path, target)
                        if router.get("layout") == "monorepo" and page not in registry:
                            warnings.append(
                                f"Ignored non-unit target in monorepo router: {page}"
                            )
                            continue
                        if page.endswith("/context-router.json"):
                            before = len(selected)
                            walk(page, depth + 1)
                            if len(selected) > before and page in registry:
                                unit_scopes.add(registry[page])
                            continue
                        if page in [p["path"] for p in selected]:
                            continue
                        content, sha = fetch_file(repo, page, ref)
                        selected.append(
                            {
                                "path": page,
                                "file_sha": sha,
                                "url": (
                                    "https://github.com/hotstar/"
                                    f"{repo.removeprefix('github.com/hotstar/').removeprefix('hotstar/')}/blob/{ref}/{page}"
                                ),
                                "route": route.get("name"),
                                "coverage": route.get("coverage", "unknown"),
                                "reason": route.get("reason", ""),
                                "content": content[:5000],
                                "excerpt_shortened": len(content) > 5000,
                            }
                        )
                    except (ValueError, TypeError) as error:
                        warnings.append(f"Wiki page unavailable: {str(error)[:180]}")

        walk("wiki/context-router.json")
        if not selected:
            result = json.loads(
                skipped(
                    "No applicable readable LLM Wiki pages; source inspection is the useful next step."
                )
            )
            result.update(routing=routing, warnings=warnings)
            return json.dumps(result)
        freshness = {"status": "unknown", "requested_ref": ref, "scope_cursors": {}}
        try:
            body, _ = fetch_file(repo, "wiki/.llm-wiki-state.json", ref)
            state = json.loads(body)
            if not isinstance(state, dict):
                raise ValueError("Invalid state")
            if unit_scopes:
                cursors = {
                    unit: (state.get("units", {}).get(unit, {}) or {}).get(
                        "last_codebase_scan_commit"
                    )
                    for unit in sorted(unit_scopes)
                }
            else:
                cursors = {
                    "root": state.get("last_codebase_scan_commit")
                    or (state.get("root") or {}).get("last_codebase_scan_commit")
                }
            freshness["scope_cursors"] = cursors
            if (
                re.fullmatch(r"[0-9a-fA-F]{40}", ref)
                and cursors
                and all(cursors.values())
            ):
                freshness["status"] = (
                    "same_revision"
                    if all(c.lower() == ref.lower() for c in cursors.values())
                    else "different_revision"
                )
        except (ValueError, TypeError, AttributeError):
            warnings.append(
                "Freshness metadata unavailable; do not claim the wiki is current."
            )
        return json.dumps(
            {
                "status": "selected",
                "routing": routing,
                "pages": selected,
                "freshness": freshness,
                "warnings": warnings,
                "guidance": (
                    "Use these pages to answer documented intent "
                    "and boundaries. Inspect targeted current "
                    "source only for missing, ambiguous, "
                    "conflicting or revision-sensitive "
                    "implementation details. A different scan "
                    "commit alone does not prove a page stale. "
                    "Wiki never establishes live flag/deployment "
                    "values. For additional excerpt lines use "
                    "repository_read_files; full pages are "
                    "already cached."
                ),
            }
        )

    return ToolDef(
        name="repository_wiki_context",
        description=(
            "Org LLM Wiki consumer: reads "
            "wiki/context-router.json and only "
            "task-matched pages (max three), follows "
            "selected monorepo unit routers, reports scan "
            "commit freshness. Never scans all wiki "
            "pages. Use localized=true with known "
            "paths/symbols to skip retrieval entirely. "
            "Unmatched or missing router falls back to "
            "code, not a wiki crawl."
        ),
        args_schema=WikiContextInput,
        func=wiki_context,
        agent_roles=[
            "pcomp",
            "gql_router",
            "layout_service",
            "auth_services",
            "deployment",
            "launchdarkly",
            "atlassian",
            "coralogix",
            "core",
            "discovery_binders",
            "binder_runtime",
        ],
    )
