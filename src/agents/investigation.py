"""Small request-scoped evidence checklist, not a second planning model."""

from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from src.agents.shared_findings import (
    shared_findings,
    upsert_shared_findings,
)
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
_NON_EVIDENCE_TOOL_NAMES = {
    "get_current_time",
    "epoch_to_time",
    "time_to_epoch",
    "resolve_runtime_scope",
    "update_investigation",
    "read_investigation_evidence",
    "read_shared_findings",
    "update_shared_findings",
}


class EvidenceCoverage(BaseModel):
    dimension: str = Field(
        min_length=1,
        max_length=64,
        description=(
            "Evidence dimension, such as environment, time_window, rollout_stage, "
            "population, metric, aggregation, units, repository_revision, or request_context."
        ),
    )
    values: list[Annotated[str, Field(max_length=180)]] = Field(
        default_factory=list,
        max_length=12,
        description="Specific values or entities actually covered by the evidence.",
    )
    status: Literal["complete", "partial", "unknown"] = "unknown"
    notes: str = Field(default="", max_length=240)


class EvidenceCheck(BaseModel):
    id: str = Field(min_length=1, max_length=60)
    question: str = Field(min_length=1, max_length=300)
    status: Literal["open", "checked", "blocked", "needs_clarification"]
    outcome: Literal["supports", "contradicts", "inconclusive"] | None = Field(
        default=None,
        description=(
            "For a checked hypothesis, record what the evidence says. Use supports or "
            "contradicts only when the check's stated scope was actually covered; otherwise use inconclusive."
        ),
    )
    evidence_call_numbers: list[int] = Field(
        default_factory=list,
        max_length=8,
        description="Optional exact call numbers from shared evidence. Cite these when reusing another task's read.",
    )
    evidence_tools: list[str] = Field(
        default_factory=list,
        max_length=8,
        description=(
            "Successful reads recorded in this investigation. Keep a check open when prior notes are the only support. "
            "User-provided service, "
            "environment, and date constraints are task inputs, not evidence tool names."
        ),
    )
    finding: str = Field(default="", max_length=700)
    next_check: str = Field(default="", max_length=400)
    coverage: list[EvidenceCoverage] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "What this check actually covers, by dimension. Record values and whether "
            "coverage is complete, partial, or unknown; do not imply unqueried scope."
        ),
    )
    missing_capability: (
        Literal[
            "github_actions",
            "github_repository",
            "harness",
            "eks",
            "coralogix",
            "atlassian",
            "launchdarkly",
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "For a blocked check only: capability genuinely absent from the tool catalog. "
            "The server verifies absence; do not cite unrelated file reads as capability evidence."
        ),
    )


class InvestigationInput(BaseModel):
    question_type: str = Field(
        default="",
        max_length=120,
        description="Optional task description; never a behavior gate.",
    )
    checks: list[EvidenceCheck] = Field(min_length=1, max_length=12)


class EvidenceReadInput(BaseModel):
    evidence_id: str
    pattern: str = Field(default="", max_length=200)
    offset: int = Field(default=0, ge=0)
    batch: int | None = Field(
        default=None,
        ge=0,
        description="Zero-based relevance-ranked batch index for a large result.",
    )


class SharedFindingInput(BaseModel):
    id: str = Field(
        min_length=1,
        max_length=80,
        description="Stable ID reused when updating this finding",
    )
    status: Literal["supported", "inference", "conflict", "open", "unreviewed"]
    finding: str = Field(
        min_length=1,
        max_length=300,
        description="One concise conclusion or unresolved point",
    )
    reasoning_chain: list[Annotated[str, Field(max_length=180)]] = Field(
        default_factory=list,
        max_length=4,
        description="Short evidence-to-conclusion links",
    )
    evidence_tools: list[Annotated[str, Field(max_length=80)]] = Field(
        default_factory=list,
        max_length=6,
        description="Successful tool names supporting this item",
    )
    sources: list[Annotated[str, Field(max_length=180)]] = Field(
        default_factory=list,
        max_length=6,
        description="Short URLs, commit refs, or other source identifiers",
    )
    coverage: list[EvidenceCoverage] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Evidence scope and completeness for this finding. Record material dimensions "
            "such as time window, rollout milestone, population, metric, aggregation and units."
        ),
    )


class UpdateSharedFindingsInput(BaseModel):
    findings: list[SharedFindingInput] = Field(min_length=1, max_length=12)


class ReadSharedFindingsInput(BaseModel):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(
        default=8,
        ge=1,
        le=32,
        description="Number of findings to read in this page, up to 32.",
    )


def successful_calls(calls: list[dict]) -> list[dict]:
    return [
        call
        for call in calls
        if not call.get("internal") and not call.get("dedup") and not failed_call(call)
    ]


def successful_evidence_tool_names(calls: list[dict]) -> set[str]:
    return {
        name
        for call in successful_calls(calls)
        if (name := str(call.get("tool", "")))
        and name not in _NON_EVIDENCE_TOOL_NAMES
        and not name.startswith("delegate_to_")
    }


def failed_call(call: dict) -> bool:
    output = str(call.get("output", "")).lstrip().lower()
    return output.startswith(
        (
            "error",
            "tool error",
            "mcp tool reported an error",
            "tool execution failed",
            "authentication required",
        )
    )


def investigation_summary(state: dict) -> str:
    return json.dumps(state.get("_investigations", {}), ensure_ascii=False)


def completed_investigation_findings(state: dict, *, max_chars: int = 12_000) -> str:
    """Put completed agent findings ahead of the raw checklist during collation."""
    investigations = state.get("_investigations", {})
    if not isinstance(investigations, dict):
        return "No completed agent findings are recorded."
    lines = [
        "Completed findings from this investigation (preserve these answers in the final response; "
        "an unresolved check does not erase a completed finding):"
    ]
    for role, ledger in investigations.items():
        if not isinstance(ledger, dict):
            continue
        for check in ledger.get("checks", []):
            if not isinstance(check, dict) or check.get("status") != "checked":
                continue
            finding = str(check.get("finding") or "").strip()
            if finding:
                coverage = check.get("coverage") or []
                coverage_text = " | coverage: not recorded"
                if coverage:
                    coverage_text = " | coverage: " + "; ".join(
                        f"{item.get('dimension')}={','.join(item.get('values', [])) or 'unspecified'} "
                        f"({item.get('status', 'unknown')})"
                        for item in coverage
                    )
                lines.append(
                    f"- [{role}/{check.get('id', 'check')}] {finding}{coverage_text}"
                )
    if len(lines) == 1:
        return "No completed agent findings are recorded."
    summary = "\n".join(lines)
    if len(summary) > max_chars:
        summary = summary[: max_chars - 32].rstrip() + "\n[additional findings omitted]"
    return summary


def completion_gap(ctx) -> dict | None:
    """Summarize explicit unresolved work for CORE's evidence reconciliation."""
    state = ctx.request_state
    ledger = state.get("_investigations", {}).get(ctx.agent_role, {})
    checks = ledger.get("checks", [])
    unresolved = [item for item in checks if item["status"] != "checked"]
    if unresolved:
        clarification = [
            item for item in unresolved if item["status"] == "needs_clarification"
        ]
        blocked = [item for item in unresolved if item["status"] == "blocked"]
        if len(clarification) + len(blocked) == len(unresolved):
            status = "needs_clarification" if clarification else "blocked"
            return {
                "is_correct": False,
                "status": status,
                "blocker": "; ".join(
                    item["finding"] or item["question"] for item in unresolved
                ),
                "issues": [item["question"] for item in unresolved],
                "next_investigations": [],
                "summary": "The original question has unresolved material checks.",
            }
        return {
            "is_correct": False,
            "status": "continue",
            "blocker": "",
            "issues": [item["question"] for item in unresolved],
            "next_investigations": [
                item["next_check"] or item["question"]
                for item in unresolved
                if item["status"] == "open"
            ][:2],
            "summary": "Resolve only these material checks; reuse the existing evidence.",
        }
    return None


def create_investigation_tools() -> list[ToolDef]:
    def update(question_type, checks):
        run = current_request_context.get()
        names = successful_evidence_tool_names(run.tool_calls_log)
        available = set(run.request_state.get("_available_tool_names", []))
        failed = {call.get("tool") for call in run.tool_calls_log if failed_call(call)}
        ids = [item["id"] for item in checks]
        if len(ids) != len(set(ids)):
            return "Error: check IDs must be unique."
        for item in checks:
            numbers = item.get("evidence_call_numbers", [])
            if any(n < 1 or n > len(run.tool_calls_log) for n in numbers):
                return "Error: cite only call numbers present in this investigation."
            if numbers and item["status"] == "checked":
                cited = [run.tool_calls_log[n - 1] for n in numbers]
                if len(successful_calls(cited)) != len(cited) or set(
                    item["evidence_tools"]
                ) != successful_evidence_tool_names(cited):
                    return "Error: cited calls must support the listed evidence tools."
            if item["status"] == "checked" and any(
                name.casefold() in {"user", "user_request"}
                for name in item["evidence_tools"]
            ):
                return (
                    f"Error: checked item {item['id']} cannot cite the user as a tool. "
                    "Treat user-provided scope as an input; cite only successful tools "
                    "for source-backed findings."
                )
            invalid_evidence = sorted(set(item["evidence_tools"]) - names)
            if item["status"] == "checked" and (
                not item["evidence_tools"] or invalid_evidence
            ):
                successful_names = ", ".join(sorted(names)) or "none yet"
                if invalid_evidence:
                    return (
                        f"Error: check {item['id']} is not recorded yet; these citations have no "
                        f"successful source result: {', '.join(invalid_evidence)}. "
                        f"Successful evidence tools available now: {successful_names}. "
                        "Keep the check open or cite only successful reads; retry the source "
                        "if the missing evidence is still needed."
                    )
                return (
                    f"Error: check {item['id']} is not recorded yet; checked findings need at least "
                    "one successful source tool. Keep it open until a source read succeeds."
                )
            if (
                item["status"] in {"blocked", "needs_clarification"}
                and not item["finding"]
            ):
                return (
                    "Error: explain the specific access/source "
                    "blocker or the clarification needed. An "
                    "unattempted source is not unavailable."
                )
            capability = item.get("missing_capability")
            if capability and item["status"] == "blocked":
                matches = sorted(
                    name
                    for name in available
                    if name.startswith(CAPABILITY_PREFIXES[capability])
                )
                if matches:
                    return (
                        f"Error: {capability} is available through {matches}. "
                        "Attempt the relevant reader; do not repeat a missing-tool claim."
                    )
                continue
            if item["status"] == "blocked" and (
                not item["evidence_tools"]
                or not any(
                    name in failed or name not in available
                    for name in item["evidence_tools"]
                )
            ):
                return (
                    "Error: a source blocker must identify a "
                    "failed tool or a tool absent from the "
                    "available catalog. An unattempted available "
                    "tool is not blocked."
                )
        role = (
            run.active_agents[-1]
            if run.active_agents
            else run.request_state.get("agent_role", "core")
        )
        ledger = run.request_state.setdefault("_investigations", {})
        previous = {item["id"]: item for item in ledger.get(role, {}).get("checks", [])}
        previous.update({item["id"]: item for item in checks})
        if len(previous) > 16:
            return (
                "Error: keep at most sixteen material checks per agent; update "
                "existing IDs rather than expanding the investigation."
            )
        ledger[role] = {
            "question_type": question_type,
            "checks": list(previous.values()),
        }
        return json.dumps(
            {
                "updated_checks": [item["id"] for item in checks],
                "total_checks": len(previous),
                "question_type": question_type,
            },
            ensure_ascii=False,
        )

    def update_shared(findings):
        run = current_request_context.get()
        successful = successful_evidence_tool_names(run.tool_calls_log)
        validated = [SharedFindingInput.model_validate(finding) for finding in findings]
        # Formatting a timestamp is ancillary to the source that reported it.
        # Never accept a conversion on its own or erase a failed/missing source read.
        for finding in validated:
            if successful.intersection(finding.evidence_tools):
                finding.evidence_tools = [
                    name
                    for name in finding.evidence_tools
                    if name not in {"epoch_to_time", "time_to_epoch"}
                ]
        identifiers = [finding.id for finding in validated]
        if len(identifiers) != len(set(identifiers)):
            return "Error: finding IDs must be unique within one update."
        for finding in validated:
            missing = sorted(set(finding.evidence_tools) - successful)
            if missing:
                successful_names = ", ".join(sorted(successful)) or "none yet"
                return (
                    f"Error: finding {finding.id} was not saved; these citations have no successful "
                    f"source result in this request: {', '.join(missing)}. Successful evidence "
                    f"tools available now: {successful_names}. Keep it open/unreviewed or cite "
                    "only successful reads."
                )
        updated_by = (
            run.active_agents[-1]
            if run.active_agents
            else run.request_state.get("agent_role", "core")
        )
        result = upsert_shared_findings(
            run.request_state,
            [finding.model_dump() for finding in validated],
            updated_by=updated_by,
        )
        if result.lstrip().startswith("Error:"):
            return result
        return json.dumps(
            {
                "updated_findings": identifiers,
                "total_findings": len(shared_findings(run.request_state)),
                "updated_by": updated_by,
            },
            ensure_ascii=False,
        )

    def read_shared(offset=0, limit=8):
        findings = sorted(
            shared_findings(current_request_context.get().request_state),
            key=lambda item: (item.get("updated_at", ""), item.get("id", "")),
            reverse=True,
        )
        end = min(len(findings), offset + limit)
        return json.dumps(
            {
                "offset": offset,
                "next_offset": end if end < len(findings) else None,
                "total_findings": len(findings),
                "items": [
                    {
                        **finding,
                        "historical": bool(finding.get("carried_forward")),
                    }
                    for finding in findings[offset:end]
                ],
            },
            ensure_ascii=False,
        )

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
                "Track up to 12 material evidence checks for your "
                "task. Start with open checks; update the "
                "same IDs as evidence arrives or a "
                "dependency/override is discovered. Do not "
                "drop an unresolved check. Checked items cite "
                "successful tool names and record actual coverage dimensions as complete, partial, or unknown. "
                "User-provided timeframe, service, and "
                "environment define the task scope; do not create a checked "
                "evidence item for them or list the user as an evidence tool. "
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
                "Read exact cached evidence from an "
                "older-result excerpt or a large-result batch by "
                "evidence_id, literal pattern, character offset or zero-based batch. "
                "Large structured results are relevance-ranked and kept record-complete "
                "where possible; oversized entries are marked as fragments. Use next_batch "
                "to fetch more. Read every batch needed to establish completeness or absence. "
                "No external call or new investigation."
            ),
            func=lambda evidence_id, pattern="", offset=0, batch=None: evidence_slice(
                current_request_context.get().request_state,
                evidence_id,
                pattern,
                offset,
                batch,
            ),
            args_schema=EvidenceReadInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="read_shared_findings",
            description=(
                "Read the request-wide findings pad shared by CORE, service agents, "
                "and Knowledge. It stores concise conclusions, evidence links, sources, "
                "and unresolved points. Results are paged in groups of 8 by default; "
                "use next_offset as offset to read more when a needed finding is not "
                "on the current page. No new research call."
            ),
            func=read_shared,
            args_schema=ReadSharedFindingsInput,
            agent_roles=roles,
        ),
        ToolDef(
            name="update_shared_findings",
            description=(
                "Add or update concise request-wide findings for every agent to reuse. "
                "Include short evidence-to-conclusion links and successful source/tool names; "
                "record actual coverage dimensions and whether each is complete, partial, or unknown; "
                "use stable IDs to revise a finding as evidence changes. Do not write private "
                "chain-of-thought; write the checkable evidence links. Keep unresolved items "
                "as open and mark contradictions explicitly."
            ),
            func=update_shared,
            args_schema=UpdateSharedFindingsInput,
            agent_roles=roles,
        ),
    ]
