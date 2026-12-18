"""Request-scoped discovery/activation without sending the full schema catalogue."""

from __future__ import annotations

import json
import logging
import re

from pydantic import BaseModel, Field

from src.agents.research_policy import knowledge_source_enabled
from src.agents.tool_selection import (
    mcp_provider_for_tool,
    select_mcp_tool_names,
)
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context

logger = logging.getLogger(__name__)

_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "the",
        "to",
        "use",
        "with",
    }
)
_GENERIC_ACTION_TERMS = frozenset(
    {
        "all",
        "check",
        "details",
        "exact",
        "fetch",
        "find",
        "get",
        "history",
        "info",
        "inspect",
        "list",
        "local",
        "lookup",
        "query",
        "read",
        "search",
        "show",
        "status",
    }
)


class DiscoverToolsInput(BaseModel):
    search: str = Field(
        default="",
        description=(
            "Optional capability keywords; searches tool names, providers and descriptions. "
            "A focused search loads matching schemas automatically. Empty lists all."
        ),
    )
    offset: int = Field(
        default=0, ge=0, description="Next page offset returned by this tool."
    )
    activate: list[str] = Field(
        default_factory=list,
        description="Optional exact tool names to enable for subsequent model turns.",
    )


def create_tool_catalog(tools: list[ToolDef], scope: str) -> ToolDef:
    catalog = {
        tool.name: tool
        for tool in tools
        if tool.shared_read or tool.needs_discovery(scope)
    }
    page_size = 6

    def terms(value: str) -> set[str]:
        return {
            word
            for word in re.findall(r"[a-z0-9]+", value.casefold())
            if len(word) > 1 and word not in _STOP_WORDS
        }

    def is_blocked_by_mcp(name: str, state: dict) -> bool:
        if name in state.get("_mcp_blocked_tools", set()):
            return True
        # Local API tools (e.g. local_harness_*) use direct API keys and remain
        # usable even when the remote MCP OAuth session for that provider is blocked.
        if name.startswith("local_"):
            return False
        return mcp_provider_for_tool(name) in state.get("_mcp_blocked_providers", set())

    def discover(search: str, offset: int, activate: list[str]) -> str:  # noqa: C901
        state = current_request_context.get().request_state
        permitted = {
            name: tool
            for name, tool in catalog.items()
            if knowledge_source_enabled(name, state)
            and not is_blocked_by_mcp(name, state)
        }
        invalid = sorted(set(activate) - permitted.keys())
        if invalid:
            return f"Error: tools unavailable or disallowed: {invalid}. Search the catalogue for permitted names."
        selection = state.setdefault("_mcp_tool_selection", {})
        selected = selection.setdefault(
            scope,
            select_mcp_tool_names("", list(catalog)),
        )
        needle = search.casefold().strip()
        normalized_needle = re.sub(r"[^a-z0-9_]+", "_", needle).strip("_")
        query_terms = terms(needle)
        specific_terms = query_terms - _GENERIC_ACTION_TERMS

        exact_match = next(
            (
                name
                for name in permitted
                if needle
                and (
                    name.casefold() == needle
                    or (normalized_needle and name.casefold() == normalized_needle)
                )
            ),
            None,
        )

        def relevance(name: str, tool: ToolDef) -> int:
            if exact_match and name == exact_match:
                return 100
            provider = mcp_provider_for_tool(name)
            searchable_name = f"{name} {provider}".casefold()
            searchable_all = f"{searchable_name} {tool.description}".casefold()
            score = 12 if needle and needle in searchable_name else 0
            for term in query_terms:
                if term in searchable_name:
                    score += 2 if term in _GENERIC_ACTION_TERMS else 6
                if term in searchable_all:
                    score += 1 if term in _GENERIC_ACTION_TERMS else 2
            return score

        matches = [
            {
                "name": name,
                "provider": mcp_provider_for_tool(name),
                "description": (
                    tool.description[:600]
                    if exact_match and name == exact_match
                    else tool.description[:180]
                ),
            }
            for name, tool in permitted.items()
            if not needle or relevance(name, tool) > 0
        ]
        matches.sort(
            key=lambda item: (
                -relevance(item["name"], permitted[item["name"]]),
                scope.removeprefix("knowledge:")
                not in permitted[item["name"]].agent_roles,
                item["name"],
            )
        )
        end = offset + page_size
        page = matches[offset:end]

        already_active: list[str] = []
        if needle and not activate:
            if exact_match is not None:
                # Exact tool-name lookup: never activate unrelated neighbors.
                # If already active, avoid mutating `selected` to preserve the prompt cache.
                if exact_match in selected:
                    already_active = [exact_match]
                    auto_activate: list[str] = []
                else:
                    auto_activate = [exact_match]
            else:
                # Require a meaningful domain match (not just a generic verb like "list"
                # or a distant runner-up) before mutating the active tool list and
                # invalidating the prompt cache.
                top_score = (
                    relevance(page[0]["name"], permitted[page[0]["name"]])
                    if page
                    else 0
                )
                min_score = max(8 if specific_terms else 5, (top_score + 1) // 2)
                # Cap speculative multi-tool auto-activation once an investigation has
                # built a large prompt prefix (or hit its research cap) so browsing
                # the catalogue does not unnecessarily invalidate the prompt cache.
                reserved_tokens = int(
                    state.get("_investigation_budget_reserved_input_tokens", 0) or 0
                )
                if state.get("_research_budget_exhausted"):
                    max_auto = 0
                elif reserved_tokens >= 250_000:
                    max_auto = 1
                else:
                    max_auto = 3
                candidates = [
                    item["name"]
                    for item in page
                    if relevance(item["name"], permitted[item["name"]]) >= min_score
                ][:max_auto]
                already_active = [name for name in candidates if name in selected]
                auto_activate = [name for name in candidates if name not in selected]
        else:
            auto_activate = []

        selected.update(activate)
        selected.update(auto_activate)
        # Share explicit activations request-wide, but keep speculative
        # search auto-activations scoped to this agent so parallel teammates
        # keep their cached prompt prefixes intact.
        if activate:
            state.setdefault("_mcp_activated_tools", set()).update(activate)
        # The model sees the discovery result before its next turn, when these
        # schemas are available. Attach guidance for activated or exact-matched
        # already-active tools so browsing unrelated catalogue pages stays inexpensive.
        activated = sorted(set(activate) | set(auto_activate))
        guidance_targets = sorted(set(activated) | set(already_active))
        guidance_store = state.get("_tool_guidance")
        tool_guidance = []
        if guidance_store is not None:
            for name in guidance_targets:
                provider = mcp_provider_for_tool(name) or "local"
                try:
                    guidance = guidance_store.guidance_for(
                        provider, name, catalog[name]
                    )
                except Exception:
                    logger.exception(
                        "[tool_guidance] could not load discovered tool guidance for %s/%s",
                        provider,
                        name,
                    )
                    continue
                if guidance:
                    tool_guidance.append(
                        {
                            "provider": provider,
                            "tool": name,
                            "guidance": guidance[:600],
                        }
                    )
        payload: dict[str, object] = {
            "activated": activated,
            "tools": page,
            "tool_guidance": tool_guidance,
            "total": len(matches),
            "next_offset": end if end < len(matches) else None,
            "note": (
                "Schemas for focused-search results are loaded automatically on the next model turn; "
                "explicitly activated tools are also loaded. Discovery is not investigation evidence."
            ),
        }
        if already_active:
            payload["already_active"] = sorted(already_active)
        return json.dumps(payload)

    return ToolDef(
        name="discover_tools",
        description=(
            "Search the complete permitted read-only tool catalogue by name/provider/description. "
            "Use focused keywords for the capability you need; the matching page of schemas is loaded "
            "automatically for the next turn, so a separate activation call is unnecessary. "
            "Use an empty search and pagination to browse all tools. You may still pass exact names in activate "
            "when needed. Selected schemas are shared with collaborating agents that have the tool bound; "
            "names are not restricted by the wording of the investigation. "
            "Prefer already-bound tools when they cover the need, as activating new schemas "
            "mid-investigation invalidates the prompt cache. If a needed tool is not currently bound, "
            "search for it before claiming it is unavailable."
        ),
        args_schema=DiscoverToolsInput,
        func=discover,
        strict_json_schema=False,
    )
