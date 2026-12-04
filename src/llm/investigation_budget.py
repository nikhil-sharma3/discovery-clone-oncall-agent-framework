"""A shared research spending stop, independent of the disabled hourly limiter."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from agents.exceptions import MaxTurnsExceeded

from src.llm.run_context import current_request_context
from src.services.llm.token_tracker import get_token_tracker


class InvestigationBudgetExceeded(MaxTurnsExceeded):
    pass


T = TypeVar("T")


async def run_with_investigation_budget(
    tools: list, request: Callable[[], Awaitable[T]]
) -> T:
    """Serialize budgeted model requests so parallel agents cannot race past the cap."""
    run = current_request_context.get(None)
    tracker = get_token_tracker()
    is_core_collation = bool(
        run
        and run.request_state.get("_core_collating")
        and run.active_agents == ("core",)
    )
    if (
        run is None
        or tracker is None
        or (
            not tools
            and run.active_agents != ("core", "branch_review")
            and not is_core_collation
        )
    ):
        return await request()
    state = run.request_state
    lock = state.setdefault("_investigation_model_lock", asyncio.Lock())
    async with lock:
        state.setdefault(
            "_investigation_budget_reserved_input_tokens",
            tracker.get_totals().get("total_input_tokens", 0),
        )
        if is_core_collation:
            maximum = int(state.get("_core_collation_max_input_tokens", 0) or 0)
            used = int(state.get("_core_collation_input_tokens", 0) or 0)
            if maximum and used >= maximum:
                state["_core_collation_budget_exhausted"] = True
                raise InvestigationBudgetExceeded(
                    f"CORE final collation budget ({maximum} cumulative input tokens) was reached. "
                    "Use the evidence already gathered and state any material remaining gap."
                )
        else:
            check_investigation_budget(tools)
        response = await request()
        usage = getattr(response, "raw_usage", None) or {}
        input_tokens = int(usage.get("input_tokens") or 0)
        if is_core_collation:
            state["_core_collation_input_tokens"] = (
                int(state.get("_core_collation_input_tokens", 0) or 0) + input_tokens
            )
        else:
            state["_investigation_budget_reserved_input_tokens"] += input_tokens
        return response


def check_investigation_budget(tools: list) -> None:
    run = current_request_context.get(None)
    tracker = get_token_tracker()
    if (
        run is None
        or tracker is None
        or (not tools and run.active_agents != ("core", "branch_review"))
    ):
        return
    state = run.request_state
    # CORE's own synthesis may use tools after the research cap, as requested.
    # Delegated agents share request_state, so they must still obey the cap while
    # CORE is collating; otherwise a follow-up delegation becomes unbounded.
    if state.get("_core_collating") and run.active_agents == ("core",):
        return
    maximum = state.get("_investigation_max_input_tokens", 0)
    # Once initialized, this is the shared research-only counter. The request
    # tracker also includes CORE collation calls, which have their own budget.
    used = int(
        state.get(
            "_investigation_budget_reserved_input_tokens",
            tracker.get_totals().get("total_input_tokens", 0),
        )
        or 0
    )
    if maximum and used >= maximum:
        state["_research_budget_exhausted"] = True
        raise InvestigationBudgetExceeded(
            f"The investigation research budget ({maximum} cumulative input tokens) was reached. "
            "Make no further research calls; preserve supported findings and the precise remaining gap."
        )
