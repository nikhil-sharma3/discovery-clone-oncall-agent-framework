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


def create_investigation_tools() -> list[ToolDef]:
    def update(question_type, checks):
        run = current_request_context.get()
        names = {call.get("tool") for call in successful_calls(run.tool_calls_log)}
        available = set(run.request_state.get("_available_tool_names", []))
        failed = {call.get("tool") for call in run.tool_calls_log if failed_call(call)}
        ids = [item["id"] for item in checks]
        if len(ids) != len(set(ids)):
            return "Error: check IDs must be unique."
        for item in checks:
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
                continue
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
                "precise gap. This is shared state, not "
                "another research step."
            ),
            func=update,
            args_schema=InvestigationInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="read_investigation_evidence",
            description=(
                "Read exact cached evidence by evidence_id, literal pattern, or character offset. "
                "Use this for older-result excerpts and locally indexed large attachments, following "
                "the evidence_id and next_offset provided with the result. Each read returns a "
                "bounded slice; request later offsets only when needed. No external call is made. "
                "Omitted content is not evidence of absence."
            ),
            func=lambda evidence_id, pattern="", offset=0: evidence_slice(
                current_request_context.get().request_state, evidence_id, pattern, offset
            ),
            args_schema=EvidenceReadInput,
            agent_roles=roles,
        ),
    ]
