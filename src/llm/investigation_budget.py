"""A shared research spending stop, independent of the disabled hourly limiter."""

from agents.exceptions import MaxTurnsExceeded

from src.llm.run_context import current_request_context
from src.services.llm.token_tracker import get_token_tracker


class InvestigationBudgetExceeded(MaxTurnsExceeded):
    pass


def check_investigation_budget(tools: list) -> None:
    run = current_request_context.get(None)
    tracker = get_token_tracker()
    if run is None or tracker is None or not tools:
        return
    state = run.request_state
    # CORE's own synthesis may use tools after the research cap, as requested.
    # Delegated agents share request_state, so they must still obey the cap while
    # CORE is collating; otherwise a follow-up delegation becomes unbounded.
    if state.get("_core_collating") and not run.active_agents:
        return
    maximum = state.get("_investigation_max_input_tokens", 0)
    if maximum and tracker.get_totals().get("total_input_tokens", 0) >= maximum:
        state["_research_budget_exhausted"] = True
        raise InvestigationBudgetExceeded(
            f"The investigation research budget ({maximum} cumulative input tokens) was reached. "
            "Make no further research calls; preserve supported findings and the precise remaining gap."
        )
