"""Request-scoped discovery/activation without sending the full schema catalogue."""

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
    stop_words = {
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

    def terms(value: str) -> set[str]:
        return {
            word
            for word in re.findall(r"[a-z0-9]+", value.casefold())
            if len(word) > 1 and word not in stop_words
        }

    def discover(search: str, offset: int, activate: list[str]) -> str:
        state = current_request_context.get().request_state
        permitted = {
            name: tool
            for name, tool in catalog.items()
            if knowledge_source_enabled(name, state)
            and name not in state.get("_mcp_blocked_tools", set())
            and mcp_provider_for_tool(name)
            not in state.get("_mcp_blocked_providers", set())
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
        query_terms = terms(needle)

        def relevance(name: str, tool: ToolDef) -> int:
            provider = mcp_provider_for_tool(name)
            searchable_name = f"{name} {provider}".casefold()
            searchable_all = f"{searchable_name} {tool.description}".casefold()
            score = 12 if needle and needle in searchable_name else 0
            score += 5 * sum(term in searchable_name for term in query_terms)
            score += 2 * sum(term in searchable_all for term in query_terms)
            return score

        matches = [
            {
                "name": name,
                "provider": mcp_provider_for_tool(name),
                "description": tool.description[:180],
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

        # A focused search only auto-activates high-relevance matches (up to 3)
        # so weak keyword hits do not bloat the tool list or bust prompt caches.
        # Weak matches remain visible in `tools` for explicit activation.
        auto_activate = (
            [
                item["name"]
                for item in page
                if relevance(item["name"], permitted[item["name"]]) >= 5
            ][:3]
            if needle and not activate
            else []
        )
        selected.update(activate)
        selected.update(auto_activate)
        # Share explicit activations request-wide, but keep speculative
        # search auto-activations scoped to this agent so parallel teammates
        # keep their cached prompt prefixes intact.
        if activate:
            state.setdefault("_mcp_activated_tools", set()).update(activate)
        # The model sees the discovery result before its next turn, when these
        # schemas are available. Attach guidance only for tools activated for
        # that turn so browsing unrelated catalogue pages stays inexpensive.
        activated = sorted(set(activate) | set(auto_activate))
        guidance_store = state.get("_tool_guidance")
        tool_guidance = []
        if guidance_store is not None:
            for name in activated:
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
        return json.dumps(
            {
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
        )

    return ToolDef(
        name="discover_tools",
        description=(
            "Search the complete permitted read-only tool catalogue by name/provider/description. "
            "Use focused keywords for the capability you need; the matching page of schemas is loaded "
            "automatically for the next turn, so a separate activation call is unnecessary. "
            "Use an empty search and pagination to browse all tools. You may still pass exact names in activate "
            "when needed. Selected schemas are shared with collaborating agents that have the tool bound; "
            "names are not restricted by the wording of the investigation. "
            "If a needed tool is not currently bound, search for it before claiming it is unavailable."
        ),
        args_schema=DiscoverToolsInput,
        func=discover,
        strict_json_schema=False,
    )
