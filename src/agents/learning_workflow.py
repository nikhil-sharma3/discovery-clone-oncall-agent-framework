from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from typing import Any

from agents import Runner
from src.agents.investigation import failed_call
from src.integrations.repository_sessions import close_repository_session
from src.llm.agent_audit_hooks import LLMUsageAuditHooks
from src.llm.async_runner import submit_async
from src.llm.run_context import AgentRunContext, current_request_context
from src.services.llm.token_tracker import bind_token_tracker, reset_token_tracker

logger = logging.getLogger(__name__)

_NON_EVIDENCE_TOOLS = {
    "get_current_time",
    "epoch_to_time",
    "time_to_epoch",
    "update_investigation",
    "read_investigation_evidence",
    "read_shared_findings",
    "update_shared_findings",
    "resolve_runtime_scope",
}

_MAX_LEARNING_EVIDENCE = 16
_MAX_LEARNING_INPUT_CHARS = 4_000
_MAX_LEARNING_OUTPUT_CHARS = 2_400
_MAX_SHARED_FINDING_CHARS = 16_000


def _learning_shared_findings(findings: list[dict] | None) -> list[dict]:
    """Pass a bounded candidate index to learning review without treating it as proof."""
    compact = []
    for finding in (findings or [])[:32]:
        if not isinstance(finding, dict):
            continue
        item = {
            "id": str(finding.get("id", ""))[:100],
            "status": str(finding.get("status", "unreviewed"))[:40],
            "finding": str(finding.get("finding", ""))[:400],
            "sources": [str(value)[:100] for value in finding.get("sources", [])[:4]],
            "evidence_tools": [
                str(value)[:100] for value in finding.get("evidence_tools", [])[:4]
            ],
            "carried_forward": bool(finding.get("carried_forward")),
        }
        candidate = [*compact, item]
        if len(json.dumps(candidate, ensure_ascii=False)) > _MAX_SHARED_FINDING_CHARS:
            break
        compact.append(item)
    return compact


def _has_pinned_code_read(evidence: list[dict]) -> bool:
    """Trigger code learning only from source lines tied to an exact repository revision."""
    return any(
        item.get("tool") in {"repository_read_files", "repository_search"}
        and re.search(
            r"(?:resolved commit|commit):\s*[0-9a-f]{40}",
            str(item.get("output") or ""),
            re.I,
        )
        for item in evidence
    )


def _bounded_input(value: Any) -> Any:
    """Keep query syntax and scope while avoiding huge request payloads."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)[:_MAX_LEARNING_INPUT_CHARS]
    if len(encoded) <= _MAX_LEARNING_INPUT_CHARS:
        return value
    if not isinstance(value, dict):
        return encoded[:_MAX_LEARNING_INPUT_CHARS]
    important = {
        "query",
        "promql",
        "expression",
        "expr",
        "filter",
        "search",
        "pattern",
        "repo",
        "owner",
        "path",
        "ref",
        "project",
        "environment",
        "service",
        "cluster",
        "cluster_name",
        "namespace",
        "start",
        "end",
        "start_time",
        "end_time",
        "datacenter",
        "source_cluster",
        "pod",
        "kind",
        "name",
        "operation",
        "resource",
        "id",
        "org_id",
        "project_id",
        "account_id",
        "pipeline_identifier",
        "pipeline_name",
        "page",
        "size",
        "max_pages",
        "all_pages",
        "statuses",
        "service_identifiers",
        "environment_identifiers",
        "execution_id",
        "execution_ids",
        "key",
        "url",
        "files",
    }
    reduced = {
        key: item
        for key, item in value.items()
        if isinstance(key, str) and key.lower() in important
    }
    # Keep the query/expression first so a long optional payload cannot crowd it out.
    query_fields = {
        "query",
        "promql",
        "expression",
        "expr",
        "filter",
        "search",
        "pattern",
    }
    reduced = dict(
        sorted(reduced.items(), key=lambda pair: pair[0].lower() not in query_fields)
    )
    encoded = json.dumps(reduced, ensure_ascii=False, default=str)
    if len(encoded) <= _MAX_LEARNING_INPUT_CHARS:
        return reduced
    bounded = {}
    for key, item in reduced.items():
        candidate = {**bounded, key: item}
        if (
            len(json.dumps(candidate, ensure_ascii=False, default=str))
            <= _MAX_LEARNING_INPUT_CHARS
        ):
            bounded = candidate
    return bounded


def _diverse_evidence(evidence: list[dict]) -> list[dict]:
    """Retain a balanced sample across tools instead of only the newest calls."""
    by_tool: dict[str, list[dict]] = defaultdict(list)
    for item in evidence:
        by_tool[str(item.get("tool") or "unknown")].append(item)
    selected = []
    while len(selected) < _MAX_LEARNING_EVIDENCE and by_tool:
        exhausted = []
        for tool, items in by_tool.items():
            if items and len(selected) < _MAX_LEARNING_EVIDENCE:
                selected.append(items.pop(0))
            if not items:
                exhausted.append(tool)
        for tool in exhausted:
            del by_tool[tool]
    return selected


def _successful_evidence(  # noqa: C901
    tool_calls: list[dict],
    evidence_tools: set[str],
) -> list[dict]:
    evidence = []
    for call in tool_calls:
        if call.get("internal") or call.get("dedup") or failed_call(call):
            continue
        if call.get("tool") not in evidence_tools:
            continue
        if call.get("tool") in _NON_EVIDENCE_TOOLS:
            continue
        if call.get("tool") in {
            "search_knowledge",
            "save_learning",
            "update_investigation",
            "read_investigation_evidence",
        } or str(call.get("tool", "")).startswith("delegate_to_"):
            continue
        output = str(call.get("output") or "").strip()
        if not output or output.lower().startswith(
            ("error:", "tool error", "authentication required", "unauthorized")
        ):
            continue
        if call.get("tool") == "fetch_urls":
            try:
                fetched = json.loads(output).get("results", [])
            except (json.JSONDecodeError, AttributeError):
                continue
            if not any(result.get("ok") for result in fetched):
                continue
        evidence.append(
            {
                "tool": call.get("tool"),
                "input": _bounded_input(call.get("input") or {}),
                "output": output
                if len(output) <= _MAX_LEARNING_OUTPUT_CHARS
                else (output[:850] + "\n[...middle omitted...]\n" + output[-300:]),
            }
        )
    return _diverse_evidence(evidence)


async def _review_learning(
    knowledge_agent: Any,
    agent_role: str,
    query: str,
    solution: str,
    evidence: list[dict],
    user_statements: list[str],
    code_was_read: bool,
    shared_findings: list[dict] | None = None,
) -> None:
    query, solution = query[:2000], solution[:4000]
    learning_findings = _learning_shared_findings(shared_findings)
    context = AgentRunContext(
        request_state={
            "_learning_evidence": evidence,
            "_learning_user_statements": user_statements,
        },
        tool_calls_log=[],
    )
    context_token = current_request_context.set(context)
    tracker, tracker_token = bind_token_tracker()
    hooks = LLMUsageAuditHooks()
    try:
        await Runner.run(
            knowledge_agent,
            (
                "Extract up to five distinct reusable learning entries, each containing up to three concise "
                "observations or explicitly labeled inferences supported by successful source evidence or exact "
                "user-authored prompts/follow-ups. Learning is query-type "
                "agnostic, but prefer information that will make future investigations "
                "faster: service/deployment/pipeline/resource names and mappings; "
                "successful Coralogix/EKS query patterns, filters, labels and resource/ownership clues; "
                "configuration flag names and what behavior they control (not current values alone); "
                "code-based architecture and dependency facts; and important, authoritative document "
                "references with their purpose and freshness. The goal is reusable knowledge about patterns, "
                "architecture, mappings, investigation methods that worked or failed, and what evidence does "
                "or does not establish—not a copy of this investigation. A one-off request, hypothetical, date, "
                "count, or time window is not reusable knowledge by itself. Keep when_to_use general enough to "
                "help with a future investigation; describe the kind of task, not this user's particular "
                "scenario. Retain a specific value in a fact only when the user explicitly asks to keep that "
                "detail, or source evidence establishes it as a stable technical fact future work needs. Keep "
                "transient details in cited evidence or scope when needed to interpret a reusable method or "
                "finding; do not turn them into general guidance. A user-mentioned hypothetical does not "
                "establish a real limit or configuration. If an investigation yields no reusable knowledge, "
                "do not save the request or its one-off parameters as a learning. Do not save "
                "transient outcomes as unqualified durable facts, such as a deployment's "
                "current status, a metric value, a flag's current variation, or a one-time "
                "incident result. Prefer the reusable identifier, query, code path, or "
                "document they revealed. A single successful run can justify a pending, precisely scoped "
                "query or tool-use learning; do not require a second run, another environment, or proof of "
                "universal reliability. When reuse is plausible but unproven, state that it worked in this run "
                "and preserve the exact scope instead of suppressing the candidate. A time-scoped observation "
                "may be proposed only when it captures a reusable investigation method or limitation; preserve "
                "its exact scope and caveat as evidence, not as general when_to_use guidance. "
                "Propose at most three short facts per entry "
                "with only the source excerpts needed to establish them; never save the investigation transcript. "
                "Keep each proposal reviewable: include the exact service/resource and environment, cluster, "
                "namespace, project, revision, or time window when relevant, plus what was checked and "
                "what the evidence does and does not establish. Use kind='observation' for direct evidence. "
                "A plausible lead that is not proven may still be proposed as kind='inference' for human "
                "approval, but cite the concrete clues, label it unverified in both the title and fact, "
                "state what was not checked, "
                "and name the source that would confirm it. For example, if evidence suggests a fleet may "
                "not be deployed in nonprod but no full workload inventory was checked, propose that as an "
                "unverified inference and request inventory/workload confirmation; never state it as fact. "
                "User statements supplied below may establish reusable organizational knowledge. When a user "
                "provides a reusable service/resource name or mapping, architecture pattern, flag meaning, query "
                "recipe, or operational finding that is not independently established in this investigation, "
                "propose it as a clearly attributed user-reported inference for human approval. Cite the exact "
                "user statement with tool='user_query' and location='user_query'; independent tool evidence is "
                "not required for this kind of proposal. Do not treat one-off questions, hypothetical values, "
                "dates, counts, or investigation parameters as reusable user knowledge merely because the user "
                "mentioned them; retain those only when the user explicitly asks to preserve that exact detail "
                "or it is a stable fact backed by source evidence. Keep reusable knowledge and its uncertainty "
                "clear. Approval accepts "
                "the user-provided information as a reusable fact. Do not present it as approved before review. "
                "Do not propose unsupported speculation or inferred root causes. "
                "Cite each fact with an exact quote, tool name, "
                "and location (input or output). A successful tool input may establish reusable query "
                "syntax or selectors, but by itself does not prove returned data or runtime state. When a "
                "successful tool call materially helped answer or narrow this investigation, prefer proposing a "
                "scoped pending candidate over omitting it. Cite input for the query and output for claims about "
                "returned results; keep each statement limited to what its excerpts establish. "
                "An empty metric result or partial listing may be proposed only as a scoped observation or "
                "inference (which exact query/listing returned no match, for which scope and time) with an "
                "explicit caveat that it does not establish absence. A definitive absence claim requires an "
                "authoritative inventory or explicitly complete search for the exact scope. Such bounded "
                "observations/inferences may help the reviewer evaluate a lead and see the next source to "
                "check. If a successful tool call materially helped answer or narrow the investigation, "
                "call save_learning for at least one concise candidate, even when the method was used only once. "
                "Call it once for each distinct entry, up to five times total. Keep related facts "
                "together and do not split one topic across entries. A blocked or incomplete investigation "
                "may still have established independent facts or supported leads; save only cited facts "
                "and clearly labeled inferences, "
                "never the unresolved conclusion. Do not suppress a useful, properly scoped candidate merely "
                "because it has not been independently repeated; human review decides whether to retain it. "
                "Do not search again or save tool failures, transient runtime values, "
                "unsupported speculation or hedge-only conclusions presented as facts. Do not search "
                "documentation or call other tools; exact "
                "duplicate facts are checked safely by save_learning.\n\n"
                "Shared findings pad (candidate index; summaries are not source evidence):\n"
                f"{json.dumps(learning_findings, ensure_ascii=False)}\n\n"
                "Review these candidates alongside the final answer. Propose reusable findings supported by "
                "the successful source evidence or exact user statements below; never cite the pad summary "
                "as proof. Do not present open, unreviewed, or carried-forward findings as current facts "
                "without matching current evidence. Keep service-specific names and technical scope in the "
                "fact, and keep when_to_use reusable across investigations.\n\n"
                + (
                    "Successful repository_read_files and cached repository_search results include a resolved "
                    "40-character commit. Inspect those exact source lines for at least one durable code clue and, "
                    "when supported, call save_learning with a concise code fact. Prefer an actual dependency, "
                    "call/ownership/configuration relationship, flag-to-behavior mapping, or architectural "
                    "boundary. Prefer a repository_read_files excerpt for behavior claims; search-result-only "
                    "evidence supports only the narrow statement shown by its matching line. Cite an exact "
                    "excerpt from repository_read_files or repository_search and include the repository, path, "
                    "and commit scope in the fact. Add a small set of directly supported "
                    "graph entities and relations so later investigations can reach connected code findings. "
                    "If the excerpt only shows routine syntax or cannot establish a durable clue, do not invent "
                    "one or create a low-value proposal.\n\n"
                    if code_was_read
                    else ""
                )
                + f"Agent: {agent_role}\nUser question:\n{query}\n\n"
                f"User-authored statements (the only text eligible for user_query citations):\n"
                f"{json.dumps(user_statements, ensure_ascii=False)}\n\n"
                f"Solution:\n{solution}\n\n"
                f"Evidence:\n{json.dumps(evidence, ensure_ascii=False)}"
            ),
            context=context,
            max_turns=8,
            hooks=hooks,
        )
        save_results = [
            str(call.get("output") or "").strip()
            for call in context.tool_calls_log
            if call.get("tool") == "save_learning"
        ]
        outcome = "no_fact_proposed"
        if save_results:
            joined = " ".join(save_results).lower()
            if "learning saved as pending" in joined:
                outcome = "pending_approval"
            elif "learning already exists" in joined:
                outcome = "duplicate"
            elif "learning rejected" in joined:
                outcome = "rejected"
            elif "not saved" in joined or "error:" in joined:
                outcome = "save_failed"
            else:
                outcome = "save_response_received"
        totals = tracker.get_totals()
        logger.info(
            "[learning] background review completed outcome=%s tokens_in=%d tokens_out=%d",
            outcome,
            totals["total_input_tokens"],
            totals["total_output_tokens"],
        )
    except Exception:
        logger.exception("[learning] background review failed")
    finally:
        close_repository_session(context.request_state)
        reset_token_tracker(tracker_token)
        current_request_context.reset(context_token)


def schedule_learning_review(
    *,
    knowledge_agent: Any,
    agent_role: str,
    query: str,
    solution: str,
    tool_calls: list[dict],
    evidence_tools: set[str],
    user_statements: list[str] | None = None,
    shared_findings: list[dict] | None = None,
) -> None:
    evidence = _successful_evidence(tool_calls, evidence_tools)
    learning_findings = _learning_shared_findings(shared_findings)
    if not evidence and not user_statements and not learning_findings:
        logger.info(
            "[learning] review skipped: no successful source evidence matched the available tools"
        )
        return
    review = _review_learning(
        knowledge_agent,
        agent_role,
        query,
        solution,
        evidence,
        user_statements or [],
        _has_pinned_code_read(evidence),
        learning_findings,
    )
    try:
        submit_async(review)
        logger.info(
            "[learning] background fact review scheduled: role=%s sources=%d",
            agent_role,
            len(evidence),
        )
    except Exception:
        review.close()
        logger.exception("[learning] could not schedule background review")
