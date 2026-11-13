"""Request-scoped discovery/activation without sending the full schema catalogue."""

import json

from pydantic import BaseModel, Field

from src.agents.research_policy import knowledge_source_enabled
from src.agents.tool_selection import is_discovered_mcp_tool, mcp_provider_for_tool, select_mcp_tool_names
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context


class DiscoverToolsInput(BaseModel):
    search: str = Field(default="", description="Optional substring of tool name, provider or description; empty lists all.")
    offset: int = Field(default=0, ge=0, description="Next page offset returned by this tool.")
    activate: list[str] = Field(default_factory=list, description="Exact tool names to enable for subsequent model turns.")


def create_tool_catalog(tools: list[ToolDef], scope: str) -> ToolDef:
    catalog = {tool.name: tool for tool in tools if is_discovered_mcp_tool(tool.name)}

    def discover(search: str, offset: int, activate: list[str]) -> str:
        state = current_request_context.get().request_state
        permitted = {
            name: tool for name, tool in catalog.items()
            if knowledge_source_enabled(name, state)
            and name not in state.get("_mcp_blocked_tools", set())
            and mcp_provider_for_tool(name) not in state.get("_mcp_blocked_providers", set())
        }
        invalid = sorted(set(activate) - permitted.keys())
        if invalid:
            return f"Error: tools unavailable or disallowed: {invalid}. Search the catalogue for permitted names."
        selected = state.setdefault("_mcp_tool_selection", {}).setdefault(
            scope, select_mcp_tool_names("", list(catalog)),
        )
        selected.update(activate)
        # Discovery is request-wide: a collaborating agent may need a schema
        # first discovered by CORE or another teammate. Each agent still has
        # its own bound tool set and access checks in to_function_tool.
        state.setdefault("_mcp_activated_tools", set()).update(activate)
        needle = search.casefold().strip()
        matches = [
            {"name": name, "provider": mcp_provider_for_tool(name), "description": tool.description[:180]}
            for name, tool in sorted(permitted.items())
            if not needle or needle in f"{name} {mcp_provider_for_tool(name)} {tool.description}".casefold()
        ]
        end = offset + 30
        return json.dumps({
            "activated": sorted(activate),
            "tools": matches[offset:end],
            "total": len(matches),
            "next_offset": end if end < len(matches) else None,
            "note": "Activated tool schemas are available on the next turn. Discovery is not investigation evidence.",
        })

    return ToolDef(
        name="discover_tools",
        description=(
            "Search the complete permitted read-only tool catalogue by name/provider/description. "
            "Use an empty search and pagination to browse all tools. Activate exact names to load their schemas "
            "on the next turn for this agent and collaborating agents that have the tool bound; "
            "names are not restricted by the wording of the investigation. "
            "If a needed tool is not currently bound, discover and activate it before claiming it is unavailable."
        ),
        args_schema=DiscoverToolsInput,
        func=discover,
        strict_json_schema=False,
    )
