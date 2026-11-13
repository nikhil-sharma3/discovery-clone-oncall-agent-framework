"""Small request-scoped evidence checklist, not a second planning model."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef
from src.llm.evidence_compaction import evidence_slice
from src.llm.run_context import current_request_context

CAPABILITY_PREFIXES = {
    "github_actions": ("github_actions_",),
    "github_repository": ("github_", "repository_"),
    "harness": ("harness_",),
    "eks": ("eks_",),
    "coralogix": ("query_coralogix_", "coralogix_"),
    "atlassian": ("rovo_", "search_atlassian", "search_jira", "search_confluence"),
    "launchdarkly": ("ld_",),
}


class EvidenceCheck(BaseModel):
    id: str = Field(min_length=1, max_length=60)
    question: str = Field(min_length=1, max_length=300)
    status: Literal["open", "checked", "blocked", "needs_clarification"]
    evidence_tools: list[str] = Field(default_factory=list, max_length=8)
    finding: str = Field(default="", max_length=700)
    next_check: str = Field(default="", max_length=400)
    blocked_by: list[str] = Field(
        default_factory=list, max_length=6,
        description="IDs of unresolved prerequisite checks in this agent checklist, not tools.",
    )
    missing_capability: (
        Literal["github_actions", "github_repository", "harness", "eks", "coralogix", "atlassian", "launchdarkly"] | None
    ) = Field(
        default=None,
        description=(
            "For a blocked check only: capability genuinely absent from the tool catalog. "
            "The server verifies absence; do not cite unrelated file reads as capability evidence."
        ),
    )


class InvestigationInput(BaseModel):
    question_type: str = Field(default="", max_length=120, description="Optional task description; never a behavior gate.")
    checks: list[EvidenceCheck] = Field(min_length=1, max_length=6)


class EvidenceReadInput(BaseModel):
    evidence_id: str
    pattern: str = Field(default="", max_length=200)
    offset: int = Field(default=0, ge=0)


def successful_calls(calls: list[dict]) -> list[dict]:
    return [call for call in calls if not call.get("internal") and not call.get("dedup") and not failed_call(call)]


def failed_call(call: dict) -> bool:
    output = str(call.get("output", "")).lstrip().lower()
    return output.startswith(
        ("error", "tool error", "mcp tool reported an error", "tool execution failed", "authentication required")
    )


def investigation_summary(state: dict) -> str:
    return json.dumps(state.get("_investigations", {}), ensure_ascii=False)


def completion_gap(ctx) -> dict | None:
    """Check explicit unresolved work; semantic verification judges evidence relevance."""
    state = ctx.request_state
    if state.get("_research_budget_exhausted"):
        return {
            "is_correct": False,
            "status": "blocked",
            "blocker": "Research budget reached; the remaining checks are unresolved.",
            "issues": ["Only partial findings are established."],
            "next_investigations": [],
            "summary": "Preserve supported findings without further research.",
        }
    stopped = [result for result in state.get("_task_results", {}).values()
               if result.get("status") in {"failed", "needs_clarification"}]
    if stopped:
        status = "needs_clarification" if any(item["status"] == "needs_clarification" for item in stopped) else "blocked"
        return {
            "is_correct": False, "status": status,
            "blocker": "; ".join(item.get("blocker") or "A required task did not complete." for item in stopped),
            "issues": [], "next_investigations": [],
            "summary": "Preserve partial findings; required evidence could not be established.",
        }
    ledger = state.get("_investigations", {}).get(ctx.agent_role, {})
    checks = ledger.get("checks", [])
    unresolved = [item for item in checks if item["status"] != "checked"]
    if unresolved:
        clarification = [item for item in unresolved if item["status"] == "needs_clarification"]
        blocked = [item for item in unresolved if item["status"] == "blocked"]
        if len(clarification) + len(blocked) == len(unresolved):
            status = "needs_clarification" if clarification else "blocked"
            return {
                "is_correct": False,
                "status": status,
                "blocker": "; ".join(item["finding"] or item["question"] for item in unresolved),
                "issues": [item["question"] for item in unresolved],
                "next_investigations": [],
                "summary": "The original question has unresolved material checks.",
            }
        return {
            "is_correct": False,
            "status": "continue",
            "blocker": "",
            "issues": [item["question"] for item in unresolved],
            "next_investigations": [item["next_check"] or item["question"] for item in unresolved if item["status"] == "open"][
                :2
            ],
            "summary": "Resolve only these material checks; reuse the existing evidence.",
        }
    return None


def _cyclic_checks(checks: dict, name: str, path: tuple = ()) -> bool:
    if name in path:
        return True
    return any(_cyclic_checks(checks, dep, (*path, name)) for dep in checks.get(name, {}).get("blocked_by", []))


def _validate_dependencies(item: dict, checks: dict) -> str | None:
    dependencies = item.get("blocked_by", [])
    if item["id"] in dependencies or any(dep not in checks for dep in dependencies):
        return "Error: blocked_by must name another check ID in this checklist."
    if item["status"] != "blocked" or not item["finding"]:
        return "Error: prerequisite-blocked checks require status blocked and a concrete finding."
    if any(checks[dep]["status"] == "checked" for dep in dependencies):
        return "Error: a checked prerequisite cannot block this check. Update the unresolved prerequisite."
    if item.get("missing_capability"):
        return "Error: blocked_by describes missing evidence, not a missing capability; leave missing_capability empty."
    return None


def _validate_source_check(item, names, available, failed) -> str | None:
    if item["status"] == "checked" and (not item["evidence_tools"] or not set(item["evidence_tools"]) <= names):
        return f"Error: checked item {item['id']} must cite successful tools already used in this investigation."
    if item["status"] in {"blocked", "needs_clarification"} and not item["finding"]:
        return (
            "Error: explain the specific access/source "
            "blocker or the clarification needed. An "
            "unattempted source is not unavailable."
        )
    capability = item.get("missing_capability")
    if capability and item["status"] == "blocked":
        matches = sorted(name for name in available if name.startswith(CAPABILITY_PREFIXES[capability]))
        if matches:
            return (
                f"Error: {capability} is available through {matches}. "
                "Attempt the relevant reader; do not repeat a missing-tool claim."
            )
        return None
    if item["status"] == "blocked" and (
        not item["evidence_tools"]
        or not any(name in failed or name not in available for name in item["evidence_tools"])
    ):
        return (
            "Error: a source blocker must identify a "
            "failed tool or a tool absent from the "
            "available catalog. An unattempted available "
            "tool is not blocked."
        )
    return None


def create_investigation_tools() -> list[ToolDef]:
    def update(question_type, checks):
        run = current_request_context.get()
        names = {call.get("tool") for call in successful_calls(run.tool_calls_log)}
        available = set(run.request_state.get("_available_tool_names", []))
        failed = {call.get("tool") for call in run.tool_calls_log if failed_call(call)}
        ids = [item["id"] for item in checks]
        if len(ids) != len(set(ids)):
            return "Error: check IDs must be unique."
        role = run.active_agents[-1] if run.active_agents else run.request_state.get("agent_role", "core")
        prior = run.request_state.get("_investigations", {}).get(role, {}).get("checks", [])
        combined = {item["id"]: item for item in [*prior, *checks]}
        if any(_cyclic_checks(combined, name) for name in combined):
            return "Error: blocked_by prerequisite checks cannot form a cycle."
        for item in checks:
            error = (_validate_dependencies(item, combined) if item.get("blocked_by")
                     else _validate_source_check(item, names, available, failed))
            if error:
                return error
        role = run.active_agents[-1] if run.active_agents else run.request_state.get("agent_role", "core")
        ledger = run.request_state.setdefault("_investigations", {})
        previous = {item["id"]: item for item in ledger.get(role, {}).get("checks", [])}
        previous.update({item["id"]: item for item in checks})
        if len(previous) > 8:
            return "Error: keep at most eight material checks; update existing IDs rather than expanding the investigation."
        ledger[role] = {"question_type": question_type, "checks": list(previous.values())}
        return json.dumps(ledger[role], ensure_ascii=False)

    roles = [
        "core",
        "pcomp",
        "auth_services",
        "layout_service",
        "gql_router",
        "deployment",
        "launchdarkly",
        "atlassian",
        "coralogix",
    ]
    return [
        ToolDef(
            name="update_investigation",
            description=(
                "Track 2–6 material evidence checks for your "
                "task. Start with open checks; update the "
                "same IDs as evidence arrives or a "
                "dependency/override is discovered. Do not "
                "drop an unresolved check. Checked items cite "
                "successful tool names; "
                "blocked/needs_clarification explain the "
                "precise gap. Missing user identifiers use needs_clarification; dependent checks use blocked_by "
                "with prerequisite check IDs. missing_capability means an absent tool, never missing inputs. "
                "This is shared state, not "
                "another research step."
            ),
            func=update,
            args_schema=InvestigationInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="read_investigation_evidence",
            description=(
                "Read exact cached evidence from an "
                "older-result excerpt by evidence_id, literal "
                "pattern or character offset. No external "
                "call or new investigation. Omitted content "
                "is not absence."
            ),
            func=lambda evidence_id, pattern="", offset=0: evidence_slice(
                current_request_context.get().request_state, evidence_id, pattern, offset
            ),
            args_schema=EvidenceReadInput,
            agent_roles=roles,
        ),
    ]
