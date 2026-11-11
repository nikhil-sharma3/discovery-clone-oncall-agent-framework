"""Agents SDK hooks that add per-turn usage to the request token tracker."""

from __future__ import annotations

import inspect
import json
import logging

from agents import RunHooks

from src.llm.run_context import AgentRunContext
from src.llm.progress import report_progress
from src.agents.tool_selection import is_discovered_mcp_tool
from src.services.llm.token_tracker import capture_debug_value, get_token_tracker

logger = logging.getLogger(__name__)


def _run_context(context) -> AgentRunContext | None:
    inner = getattr(context, "context", None)
    return inner if isinstance(inner, AgentRunContext) else None


class LLMUsageAuditHooks(RunHooks):
    @staticmethod
    def _assistant_text(response) -> str:
        parts: list[str] = []
        for item in getattr(response, "output", []) or []:
            item_type = getattr(item, "type", None)
            if item_type == "message":
                for content in getattr(item, "content", []) or []:
                    if getattr(content, "type", None) == "output_text":
                        text = getattr(content, "text", None)
                        if isinstance(text, str) and text:
                            parts.append(text)
            elif item_type == "reasoning":
                for bucket, label in (
                    (getattr(item, "summary", None), "summary"),
                    (getattr(item, "content", None), "trace"),
                ):
                    for content in bucket or []:
                        text = getattr(content, "text", None)
                        if not isinstance(text, str) or not text:
                            continue
                        parts.append(("[reasoning] " if not parts else "") + text)
                        if label == "summary":
                            break
        return "".join(parts)

    async def on_llm_start(self, context, agent, system_prompt, input_items) -> None:
        try:
            await self._record_llm_start(
                context, agent, system_prompt, input_items
            )
            run_context = _run_context(context)
            if run_context is not None:
                name = str(getattr(agent, "name", "Agent")).replace("_", " ").title()
                report_progress(
                    run_context.progress_callback,
                    "thinking",
                    f"{name} is working through the current step",
                )
        except Exception:
            logger.exception("[llm_audit_hook] on_llm_start failed")

    @staticmethod
    async def _record_llm_start(context, agent, system_prompt, input_items) -> None:
        run_context = _run_context(context)
        if run_context is None:
            return

        current_offset = len(run_context.tool_calls_log)
        called_tools = [
            entry.get("tool")
            for entry in run_context.tool_calls_log[
                run_context.audit_tool_log_offset : current_offset
            ]
            if isinstance(entry, dict) and not entry.get("internal")
        ]
        if run_context.audit_prev_request is not None:
            run_context.audit_prev_request["tools_called"] = [
                name for name in called_tools if isinstance(name, str)
            ]
            run_context.audit_prev_request = None
        run_context.audit_tool_log_offset = current_offset

        tracker = get_token_tracker()
        if tracker is None:
            return
        input_items_mode = "full"
        audit_input = input_items
        if isinstance(input_items, list | tuple):
            current_length = len(input_items)
            offset = run_context.audit_input_offset
            if current_length < offset:
                offset = 0
            audit_input = list(input_items[offset:])
            run_context.audit_input_offset = current_length
            input_items_mode = "turn_delta"
        tracker.track_request(
            model=str(getattr(agent.model, "model", agent.model)),
            service=f"agent:{agent.name}",
            raw_usage=None,
            system_prompt=system_prompt,
            input_items=audit_input,
            tools_available=await LLMUsageAuditHooks._available_tools(
                context, agent, run_context
            ),
            input_items_mode=input_items_mode,
            status="started",
        )
        run_context.audit_current_request = tracker.llm_requests[-1]

    @staticmethod
    async def _available_tools(context, agent, run_context) -> list[dict]:
        role = str(getattr(agent, "name", ""))
        if role == "knowledge":
            agent_role = run_context.request_state.get("agent_role")
            scope = f"knowledge:{agent_role}" if agent_role else None
        else:
            scope = role
        selection = run_context.request_state.get("_mcp_tool_selection", {})
        selected_names = selection.get(scope) if scope else None
        tools: list[dict] = []
        for tool in getattr(agent, "tools", []) or []:
            name = str(getattr(tool, "name", ""))
            if not name:
                continue
            if (
                selected_names is not None
                and is_discovered_mcp_tool(name)
                and name not in selected_names
            ):
                continue
            enabled = getattr(tool, "is_enabled", True)
            if callable(enabled):
                try:
                    enabled = enabled(context, agent)
                    if inspect.isawaitable(enabled):
                        enabled = await enabled
                except Exception:
                    enabled = True
            if enabled is not False:
                schema = getattr(tool, "params_json_schema", None) or {}
                properties = schema.get("properties") if isinstance(schema, dict) else {}
                properties = properties if isinstance(properties, dict) else {}
                description = str(getattr(tool, "description", "") or "")
                tools.append(
                    {
                        "name": name,
                        "description": description[:300],
                        "parameter_names": list(properties),
                        "required_parameters": schema.get("required", [])
                        if isinstance(schema, dict)
                        else [],
                        "schema_chars": len(
                            json.dumps(schema, ensure_ascii=False, default=str)
                        ),
                    }
                )
        return tools

    async def on_llm_end(self, context, agent, response) -> None:
        try:
            self._record_llm_end(context, agent, response)
        except Exception:
            logger.exception("[llm_audit_hook] on_llm_end failed")

    def _record_llm_end(self, context, agent, response) -> None:
        tracker = get_token_tracker()
        run_context = _run_context(context)
        if tracker is None or run_context is None:
            return

        response_text = self._assistant_text(response)
        pending_entry = run_context.audit_current_request
        if pending_entry is None:
            pending_entry = {
                "service": f"agent:{agent.name}",
                "model": str(getattr(agent.model, "model", agent.model)),
                "tools_called": [],
            }
            tracker.llm_requests.append(pending_entry)
        pending_entry.update(
            {
                "response_id": getattr(response, "response_id", None),
                "raw_usage": getattr(response, "raw_usage", None),
                "response_text": capture_debug_value(response_text),
                "status": getattr(response, "status", "completed"),
                "incomplete_details": capture_debug_value(
                    getattr(response, "incomplete_details", None)
                ),
            }
        )
        run_context.audit_prev_request = pending_entry
        run_context.audit_current_request = None

    @staticmethod
    def record_error(run_context: AgentRunContext, error: Exception) -> None:
        entry = run_context.audit_current_request
        if entry is None:
            return
        entry["status"] = "error"
        entry["error"] = capture_debug_value(str(error))
        run_context.audit_current_request = None
