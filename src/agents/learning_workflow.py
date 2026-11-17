from __future__ import annotations

import json
import logging
from collections import defaultdict
from typing import Any

from agents import Runner
from src.agents.investigation import failed_call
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
    "resolve_runtime_scope",
}

_MAX_LEARNING_EVIDENCE = 8
_MAX_LEARNING_INPUT_CHARS = 2_500
_MAX_LEARNING_OUTPUT_CHARS = 1_200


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
        "query", "promql", "expression", "expr", "filter", "search", "pattern",
        "repo", "owner", "path", "ref", "project", "environment", "service",
        "cluster", "cluster_name", "namespace", "start", "end", "start_time",
        "end_time", "datacenter", "source_cluster", "pod", "kind", "name",
        "operation", "resource", "id", "key", "url", "files",
    }
    reduced = {
        key: item for key, item in value.items()
        if isinstance(key, str) and key.lower() in important
    }
    # Keep the query/expression first so a long optional payload cannot crowd it out.
    query_fields = {"query", "promql", "expression", "expr", "filter", "search", "pattern"}
    reduced = dict(sorted(reduced.items(), key=lambda pair: pair[0].lower() not in query_fields))
    encoded = json.dumps(reduced, ensure_ascii=False, default=str)
    if len(encoded) <= _MAX_LEARNING_INPUT_CHARS:
        return reduced
    bounded = {}
    for key, item in reduced.items():
        candidate = {**bounded, key: item}
        if len(json.dumps(candidate, ensure_ascii=False, default=str)) <= _MAX_LEARNING_INPUT_CHARS:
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


def _successful_evidence(tool_calls: list[dict], evidence_tools: set[str]) -> list[dict]:  # noqa: C901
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
        if not output or output.lower().startswith(("error:", "tool error", "authentication required", "unauthorized")):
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
                "output": output if len(output) <= _MAX_LEARNING_OUTPUT_CHARS else (
                    output[:850] + "\n[...middle omitted...]\n" + output[-300:]
                ),
            }
        )
    return _diverse_evidence(evidence)


async def _review_learning(
    knowledge_agent: Any,
    agent_role: str,
    query: str,
    solution: str,
    evidence: list[dict],
) -> None:
    query, solution = query[:2000], solution[:4000]
    context = AgentRunContext(
        request_state={"_learning_evidence": evidence, "_learning_user_query": query},
        tool_calls_log=[],
    )
    context_token = current_request_context.set(context)
    tracker, tracker_token = bind_token_tracker()
    hooks = LLMUsageAuditHooks()
    try:
        await Runner.run(
            knowledge_agent,
            (
                "Extract up to three distinct reusable learning entries, each containing up to three concise "
                "observations or explicitly labeled "
                "inferences supported by successful source evidence. Learning is query-type "
                "agnostic, but prefer information that will make future investigations "
                "faster: service/deployment/pipeline/resource names and mappings; "
                "working query syntax, label names and diagnostic patterns; code-based "
                "architecture and dependency facts; and important, authoritative "
                "document references with their purpose and freshness. Do not save "
                "transient outcomes as unqualified durable facts, such as a deployment's "
                "current status, a metric value, a flag's current variation, or a one-time "
                "incident result. Prefer the reusable identifier, query, code path, or "
                "document they revealed. A time-scoped observation may be proposed only "
                "when it captures a reusable investigation attempt or limitation, with "
                "the exact scope and caveat preserved for human review. "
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
                "When the user explicitly corrects or clarifies a reusable service/resource name or mapping, "
                "and successful source results independently identify the named services/resources, propose "
                "that mapping as an unverified inference for human review if the sources do not directly prove "
                "the relationship. Cite the exact user-query wording (tool='user_query', location='user_query') "
                "and exact source-result excerpts for the named entities. The user-provided correction is a "
                "lead for review, not proof that the mapping is implemented or authoritative. Keep the fact "
                "statement itself as a concise declarative claim; kind='inference' and the title mark it as "
                "unverified during review. This lets human approval promote it cleanly to a fact. "
                "Do not propose unsupported speculation or inferred root causes. "
                "Cite each fact with an exact quote, tool name, "
                "and location (input or output). A successful tool input may establish reusable query "
                "syntax or selectors, but by itself does not prove returned data or runtime state. "
                "An empty metric result or partial listing may be proposed only as a scoped observation or "
                "inference (which exact query/listing returned no match, for which scope and time) with an "
                "explicit caveat that it does not establish absence. A definitive absence claim requires an "
                "authoritative inventory or explicitly complete search for the exact scope. Such bounded "
                "observations/inferences may help the reviewer evaluate a lead and see the next source to "
                "check. If so, "
                "call save_learning once for each distinct entry, up to three times total. Keep related facts "
                "together and do not split one topic across entries. A blocked or incomplete investigation "
                "may still have established independent facts or supported leads; save only cited facts "
                "and clearly labeled inferences, "
                "never the unresolved conclusion. Otherwise do not call save_learning. "
                "Do not search again or save tool failures, transient runtime values, "
                "unsupported speculation or hedge-only conclusions presented as facts. Do not search "
                "documentation or call other tools; exact "
                "duplicate facts are checked safely by save_learning.\n\n"
                f"Agent: {agent_role}\nUser question:\n{query}\n\n"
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
) -> None:
    evidence = _successful_evidence(tool_calls, evidence_tools)
    if not evidence:
        logger.info("[learning] review skipped: no successful source evidence matched the available tools")
        return
    review = _review_learning(knowledge_agent, agent_role, query, solution, evidence)
    try:
        submit_async(review)
        logger.info("[learning] background fact review scheduled: role=%s sources=%d", agent_role, len(evidence))
    except Exception:
        review.close()
        logger.exception("[learning] could not schedule background review")
