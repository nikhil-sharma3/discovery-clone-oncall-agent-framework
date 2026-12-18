"""Request-scoped state and execution for Agents SDK runs."""

from __future__ import annotations

import asyncio

from agents import Agent, Runner
from src.llm.async_runner import run_async
from src.llm.evidence_compaction import compact_model_input
from src.llm.progress import (
    JobAbortedError,
    ProgressCallback,
    get_cancel_token,
    is_abort_error,
    raise_if_cancelled,
)
from src.llm.run_context import AgentRunContext, current_request_context


def run_agent(
    agent: Agent,
    input: str | list,
    *,
    request_state: dict,
    tool_calls_log: list[dict] | None = None,
    progress_callback: ProgressCallback | None = None,
    max_turns: int = 8,
) -> str:
    raise_if_cancelled(request_state)
    try:
        return run_async(
            run_agent_in_event_loop(
                agent,
                input,
                request_state=request_state,
                tool_calls_log=tool_calls_log,
                progress_callback=progress_callback,
                max_turns=max_turns,
            )
        )
    except asyncio.CancelledError as error:
        cancel_token = get_cancel_token(request_state)
        if cancel_token is not None and cancel_token.is_cancelled():
            raise JobAbortedError("Aborted by user.") from error
        raise


async def run_agent_in_event_loop(
    agent: Agent,
    input: str | list,
    *,
    request_state: dict,
    tool_calls_log: list[dict] | None = None,
    progress_callback: ProgressCallback | None = None,
    active_agents: tuple[str, ...] | None = None,
    max_turns: int = 8,
) -> str:
    """Run directly on the caller's async loop without synchronously re-entering it."""
    from src.llm.agent_audit_hooks import LLMUsageAuditHooks

    cancel_token = get_cancel_token(request_state)
    if cancel_token is not None and cancel_token.is_cancelled():
        raise asyncio.CancelledError("Aborted by user.")

    context = AgentRunContext(
        request_state=request_state,
        tool_calls_log=tool_calls_log if tool_calls_log is not None else [],
        progress_callback=progress_callback,
        active_agents=active_agents or (agent.name,),
    )
    active = request_state.setdefault("_active_agent_roles", set())
    owns_registration = agent.name not in active
    active.add(agent.name)
    token = current_request_context.set(context)
    unregister_cancel = None
    if cancel_token is not None:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        if task is not None:

            def _cancel_task() -> None:
                if not loop.is_closed():
                    try:
                        loop.call_soon_threadsafe(task.cancel)
                    except RuntimeError:
                        pass

            unregister_cancel = cancel_token.register_hook(_cancel_task)
    try:
        try:
            result = await Runner.run(
                agent,
                input,
                context=context,
                max_turns=max_turns,
                hooks=LLMUsageAuditHooks(),
                run_config={"call_model_input_filter": compact_model_input},
            )
        except Exception as error:
            if is_abort_error(error):
                raise
            if cancel_token is not None and cancel_token.is_cancelled():
                raise asyncio.CancelledError("Aborted by user.") from error
            LLMUsageAuditHooks.record_error(context, error)
            raise
    finally:
        if unregister_cancel is not None:
            unregister_cancel()
        current_request_context.reset(token)
        if owns_registration:
            active.discard(agent.name)
    if cancel_token is not None and cancel_token.is_cancelled():
        raise asyncio.CancelledError("Aborted by user.")
    return (result.final_output or "").strip()
