from __future__ import annotations

import json

from agents import FunctionTool, RunContextWrapper
from src.agents.research_policy import (
    knowledge_source_enabled,
)
from src.agents.runtime_scope import runtime_scope_error
from src.agents.tool_selection import is_discovered_mcp_tool, mcp_provider_for_tool, select_mcp_tool_names
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import AgentRunContext
from src.llm.tool_call_runtime import QuotaMap, invoke_tool

__all__ = ["QuotaMap", "to_function_tool"]


def to_function_tool(  # noqa: C901
    tool: ToolDef,
    *,
    quotas: QuotaMap | None = None,
    tool_selection_scope: str | None = None,
) -> FunctionTool:
    async def on_invoke(
        ctx: RunContextWrapper[AgentRunContext],
        arguments_json: str,
    ) -> str:
        if not knowledge_source_enabled(tool.name, ctx.context.request_state):
            return (
                "Error: This knowledge source was explicitly disabled by the user for this investigation."
            )
        try:
            arguments = json.loads(arguments_json)
        except (json.JSONDecodeError, TypeError) as exc:
            return f"Tool error ({tool.name}): invalid JSON arguments: {exc}"
        if not isinstance(arguments, dict):
            return f"Tool error ({tool.name}): arguments must be a JSON object"
        scope_error = runtime_scope_error(tool.name, arguments, ctx.context.request_state)
        if scope_error:
            return scope_error
        return await invoke_tool(ctx, tool, arguments, quotas=quotas)

    def is_enabled(ctx: RunContextWrapper[AgentRunContext], _agent) -> bool:
        if not knowledge_source_enabled(tool.name, ctx.context.request_state):
            return False
        if tool_selection_scope is None or not is_discovered_mcp_tool(tool.name):
            return True
        request_state = getattr(ctx.context, "request_state", {})
        if tool.name in request_state.get("_mcp_blocked_tools", set()):
            return False
        provider = mcp_provider_for_tool(tool.name)
        if provider in request_state.get("_mcp_blocked_providers", set()):
            return False
        selection = request_state.get("_mcp_tool_selection", {})
        selected_anywhere = any(
            tool.name in selected_names
            for selected_names in selection.values()
            if isinstance(selected_names, (set, list, tuple))
        )
        if selected_anywhere:
            return True
        selected_names = selection.get(tool_selection_scope)
        if selected_names is None:
            selected_names = select_mcp_tool_names("", [tool.name])
        # MCP selection and activation are request-wide. Every collaborator and
        # verification can use schemas selected earlier, while provider blocks
        # and read-only checks above still apply.
        return (
            tool.name in selected_names
            or tool.name in request_state.get("_mcp_activated_tools", set())
        )

    return FunctionTool(
        name=tool.name,
        description=tool.description,
        params_json_schema=tool.args_schema.model_json_schema(),
        on_invoke_tool=on_invoke,
        strict_json_schema=tool.strict_json_schema,
        is_enabled=is_enabled,
    )


def bind_tools(tools: list[ToolDef], *, quotas: QuotaMap | None = None, scope: str | None = None) -> list[FunctionTool]:
    """Bind a small initial surface and an explicit activation path for every deferred tool."""
    from src.llm.tool_catalog import create_tool_catalog

    bound = [to_function_tool(tool, quotas=quotas, tool_selection_scope=scope) for tool in tools]
    if scope and any(is_discovered_mcp_tool(tool.name) for tool in tools):
        bound.append(to_function_tool(create_tool_catalog(tools, scope)))
    return bound
