"""Task completion is explicit evidence state, not just a returned string."""

import json


def task_outcome(state: dict, task, finding: str, raw: str = "") -> dict:
    checks = state.get("_investigations", {}).get(task.agent, {}).get("checks", [])
    unresolved = [check for check in checks if check.get("status") != "checked"]
    failure = state.get("_agent_failures", {}).get(task.agent)
    status, blocker = "complete", ""
    if failure:
        status, blocker = "failed", failure["message"]
    elif unresolved:
        statuses = {check.get("status") for check in unresolved}
        status = ("incomplete" if "open" in statuses else
                  "needs_clarification" if "needs_clarification" in statuses else "blocked")
        blocker = "; ".join(check.get("finding") or check["question"] for check in unresolved)
    else:
        try:
            result = json.loads(raw)
        except (ValueError, TypeError):
            result = {}
        if isinstance(result, dict) and result.get("status") in {"blocked", "needs_clarification", "incomplete"}:
            status = result["status"]
            blocker = str(result.get("blocker") or finding)
    return {"agent": task.agent, "status": status, "findings": finding, "blocker": blocker}


def skip_unready_tasks(ctx, pending: list, completed: dict) -> None:
    state = ctx.request_state
    results = state["_task_results"]
    for task in list(pending):
        unmet = [dep for dep in task.depends_on if dep in results and results[dep]["status"] != "complete"]
        if not unmet and not state.get("_research_budget_exhausted"):
            continue
        reason = (f"Required prior tasks did not establish the needed evidence: {', '.join(unmet)}."
                  if unmet else "The shared research budget was reached.")
        finding = f"Not run: {task.agent}. {reason} Reuse prior findings; resolve the prerequisite before investigating."
        results[task.id] = {"agent": task.agent, "status": "skipped", "findings": finding,
                            "blocker": reason, "blocked_by": unmet}
        completed[task.id] = finding
        pending.remove(task)
        state["_planned_agent_roles"].discard(task.agent)
        state.setdefault("trace", []).append({
            "event": "planned_task_skipped", "id": task.id, "agent": task.agent,
            "reason": reason, "blocked_by": unmet,
        })


def budget_summary(state: dict, fallback: str = "") -> str:
    """Finish from existing short findings, not raw tool payloads or task instructions."""
    if "_task_results" not in state:
        return fallback
    checks = [check for ledger in state.get("_investigations", {}).values() for check in ledger.get("checks", [])]
    facts = [check["finding"] for check in checks if check.get("status") == "checked" and check.get("finding")]
    if not facts:
        facts = [result["findings"] for result in state["_task_results"].values()
                 if result.get("status") == "complete" and len(result.get("findings", "")) <= 1000]
    gaps = [check.get("finding") or check["question"] for check in checks if check.get("status") != "checked"]
    parts = ["Research budget reached; the remaining checks are unresolved."]
    if facts:
        parts.append(facts[0])
    if gaps:
        parts.append("Remaining gap: " + gaps[0])
    else:
        parts.append("No completed conclusion was established. Source evidence is preserved in the run details.")
    return "\n\n".join(parts)
