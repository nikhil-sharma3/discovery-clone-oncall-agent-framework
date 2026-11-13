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
        return  # Final synthesis/review has no tools and can preserve partial findings.
    state = run.request_state
    maximum = state.get("_investigation_max_input_tokens", 0)
    if maximum and tracker.get_totals().get("total_input_tokens", 0) >= maximum:
        state["_research_budget_exhausted"] = True
        raise InvestigationBudgetExceeded(
            f"The investigation research budget ({maximum} cumulative input tokens) was reached. "
            "Make no further research calls; preserve supported findings and the precise remaining gap."
        )


def reserve_model_input(tools: list, model_input, instructions) -> int:
    """Reserve estimated input before dispatch so parallel peers cannot spend the same headroom."""
    import json

    run = current_request_context.get(None)
    tracker = get_token_tracker()
    if run is None or tracker is None:
        return 0
    check_investigation_budget(tools)
    state = run.request_state
    maximum = state.get("_investigation_max_input_tokens", 0)
    if not maximum:
        return 0
    observed = [int((item.get("raw_usage") or {}).get("input_tokens", 0)) for item in tracker.llm_requests]
    estimate = max([1, len(json.dumps([instructions, model_input], default=str)) // 3, *observed])
    spent = max(tracker.get_totals().get("total_input_tokens", 0), state.get("_budget_completed_input", 0))
    reserved = state.get("_budget_reserved_input", 0)
    if spent + reserved + estimate > maximum:
        state["_research_budget_exhausted"] = True
        state.setdefault("trace", []).append({
            "event": "research_budget_stop", "consumed_input_tokens": spent,
            "reserved_input_tokens": reserved, "estimated_next_input_tokens": estimate, "max_input_tokens": maximum,
        })
        raise InvestigationBudgetExceeded(
            f"Investigation research budget reached: {spent} input tokens consumed, {reserved} reserved "
            f"for in-flight calls; next estimated input {estimate} exceeds the {maximum} token budget."
        )
    state["_budget_completed_input"] = spent
    state["_budget_reserved_input"] = reserved + estimate
    return estimate


def release_model_input(reservation: int, response=None) -> None:
    run = current_request_context.get(None)
    if run is None or not reservation:
        return
    state = run.request_state
    state["_budget_reserved_input"] = max(0, state.get("_budget_reserved_input", 0) - reservation)
    used = int(getattr(getattr(response, "usage", None), "input_tokens", 0) or 0)
    state["_budget_completed_input"] = state.get("_budget_completed_input", 0) + used
    maximum = state.get("_investigation_max_input_tokens", 0)
    if maximum and state["_budget_completed_input"] >= maximum:
        state["_research_budget_exhausted"] = True
