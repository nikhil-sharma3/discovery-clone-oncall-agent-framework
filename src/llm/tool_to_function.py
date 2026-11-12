from __future__ import annotations

import json

from agents import FunctionTool, RunContextWrapper
from src.agents.research_policy import (
    documentation_enabled,
    is_external_documentation_tool,
)
from src.agents.runtime_scope import runtime_scope_error
from src.agents.tool_selection import is_discovered_mcp_tool, mcp_provider_for_tool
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
        if is_external_documentation_tool(tool.name) and not documentation_enabled(ctx.context.request_state):
            return (
                "Error: External documentation research was not requested. Use repository evidence for code/config questions."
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
        if is_external_documentation_tool(tool.name) and not documentation_enabled(ctx.context.request_state):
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
        selected_names = selection.get(tool_selection_scope)
        return selected_names is None or tool.name in selected_names

    return FunctionTool(
        name=tool.name,
        description=tool.description,
        params_json_schema=tool.args_schema.model_json_schema(),
        on_invoke_tool=on_invoke,
        strict_json_schema=tool.strict_json_schema,
        is_enabled=is_enabled,
    )
