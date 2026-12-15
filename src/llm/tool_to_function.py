from __future__ import annotations

import json
import re
from typing import Any

from agents import (
    FunctionTool,
    RunContextWrapper,
    ToolOutputFileContent,
    ToolOutputImage,
    ToolOutputText,
)
from src.agents.research_policy import (
    knowledge_source_enabled,
)
from src.agents.runtime_scope import runtime_scope_error
from src.agents.tool_selection import mcp_provider_for_tool, select_mcp_tool_names
from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import AgentRunContext
from src.llm.tool_call_runtime import QuotaMap, invoke_tool

__all__ = ["QuotaMap", "to_function_tool"]

_MCP_CONTENT_REF_RE = re.compile(r"\n\[mcp-content-for-model:([a-f0-9]{24})\]")


def to_function_tool(  # noqa: C901
    tool: ToolDef,
    *,
    quotas: QuotaMap | None = None,
    tool_selection_scope: str | None = None,
) -> FunctionTool:
    async def on_invoke(
        ctx: RunContextWrapper[AgentRunContext],
        arguments_json: str,
    ) -> Any:
        if not knowledge_source_enabled(tool.name, ctx.context.request_state):
            return "Error: This knowledge source was explicitly disabled by the user for this investigation."
        try:
            arguments = json.loads(arguments_json)
        except (json.JSONDecodeError, TypeError) as exc:
            return f"Tool error ({tool.name}): invalid JSON arguments: {exc}"
        if not isinstance(arguments, dict):
            return f"Tool error ({tool.name}): arguments must be a JSON object"
        scope_error = runtime_scope_error(
            tool.name, arguments, ctx.context.request_state
        )
        if scope_error:
            return scope_error
        result = await invoke_tool(ctx, tool, arguments, quotas=quotas)
        content_store = ctx.context.request_state.get("_mcp_content_outputs", {})
        matches = list(_MCP_CONTENT_REF_RE.finditer(result))
        if not matches:
            return result

        # The MCP bridge stores bytes outside tool logs and returns opaque refs.
        # Convert them to typed model input so images and arbitrary attachments
        # reach the model without copying their bytes into tool logs.
        outputs: list[ToolOutputImage | ToolOutputFileContent | ToolOutputText] = []
        cursor = 0
        for match in matches:
            preceding = result[cursor : match.start()].strip()
            if preceding:
                outputs.append(ToolOutputText(text=preceding))
            content = content_store.get(match.group(1))
            if content and content["kind"] == "image":
                outputs.append(
                    ToolOutputImage(
                        image_url=f"data:{content['mime_type']};base64,{content['data']}",
                        detail="high",
                    )
                )
            elif content:
                mime_type = str(content.get("mime_type") or "").lower().split(";", 1)[0]
                if mime_type in {"application/octet-stream", "binary/octet-stream"}:
                    # Generic binary MIME types are rejected by the Responses API.
                    # Keep the request-local bytes available to run_python, but do
                    # not attach them to the next model request.
                    outputs.append(
                        ToolOutputText(
                            text=(
                                f"[Attachment {content.get('filename') or 'file'} was returned "
                                "as an unrecognized binary type and was not sent to the model. "
                                "Its bytes remain available for local processing with run_python.]"
                            )
                        )
                    )
                else:
                    outputs.append(
                        ToolOutputFileContent(
                            file_data=f"data:{mime_type};base64,{content['data']}",
                            filename=content["filename"],
                        )
                    )
            else:
                outputs.append(
                    ToolOutputText(
                        text="[Image bytes are no longer available in this request.]"
                    )
                )
            cursor = match.end()
        trailing = result[cursor:].strip()
        if trailing:
            outputs.append(ToolOutputText(text=trailing))
        return outputs

    def is_enabled(ctx: RunContextWrapper[AgentRunContext], _agent) -> bool:
        if not knowledge_source_enabled(tool.name, ctx.context.request_state):
            return False
        if tool_selection_scope is None or not tool.needs_discovery(
            tool_selection_scope
        ):
            return True
        request_state = getattr(ctx.context, "request_state", {})
        if tool.name in request_state.get("_mcp_blocked_tools", set()):
            return False
        provider = mcp_provider_for_tool(tool.name)
        if not tool.name.startswith("local_") and provider in request_state.get(
            "_mcp_blocked_providers", set()
        ):
            return False
        selection = request_state.get("_mcp_tool_selection", {})
        selected_names = selection.get(tool_selection_scope)
        if selected_names is None or tool_selection_scope == "verification":
            if any(
                tool.name in names
                for names in selection.values()
                if isinstance(names, (set, list, tuple))
            ):
                return True
            if selected_names is None:
                selected_names = select_mcp_tool_names("", [tool.name])
        # Keep per-scope discovery isolated for active service agents so one
        # agent's search does not invalidate another agent's prompt cache, while
        # verification and explicit activations remain shared request-wide.
        return tool.name in selected_names or tool.name in request_state.get(
            "_mcp_activated_tools", set()
        )

    return FunctionTool(
        name=tool.name,
        description=tool.description,
        params_json_schema=tool.args_schema.model_json_schema(),
        on_invoke_tool=on_invoke,
        strict_json_schema=tool.strict_json_schema,
        is_enabled=is_enabled,
    )


def bind_tools(
    tools: list[ToolDef], *, quotas: QuotaMap | None = None, scope: str | None = None
) -> list[FunctionTool]:
    """Bind a small initial surface and a search-to-load path for deferred tools."""
    from src.llm.tool_catalog import create_tool_catalog

    bound = [
        to_function_tool(tool, quotas=quotas, tool_selection_scope=scope)
        for tool in tools
    ]
    if scope and any(tool.shared_read or tool.needs_discovery(scope) for tool in tools):
        bound.append(to_function_tool(create_tool_catalog(tools, scope)))
    return bound
