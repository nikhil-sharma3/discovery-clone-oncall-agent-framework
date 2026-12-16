from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from typing import Any

from agents import Runner
from agents.exceptions import MaxTurnsExceeded
from src.agents.investigation import failed_call
from src.integrations.repository_sessions import close_repository_session
from src.llm.agent_audit_hooks import LLMUsageAuditHooks
from src.llm.async_runner import run_async, submit_async
from src.llm.evidence_compaction import (
    clear_request_evidence_cache,
    compact_model_input,
)
from src.llm.run_context import AgentRunContext, current_request_context
from src.services.llm.token_tracker import bind_token_tracker, reset_token_tracker

logger = logging.getLogger(__name__)

_NON_EVIDENCE_TOOLS = {
    "get_current_time",
    "epoch_to_time",
    "time_to_epoch",
    "update_investigation",
    "read_investigation_evidence",
    "process_investigation_evidence",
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


def _redact_learning_value(value: Any) -> Any:
    """Remove secret-bearing fields and URL parameters before storing tool examples."""
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if re.search(
                r"(?i)(password|passwd|secret|credential|authorization|cookie|api[_-]?key|[a-z0-9_-]*token|signature|\bsig\b|jwt|session|auth|state|code)",  # noqa: E501
                str(key),
            ):
                continue
            cleaned[key] = _redact_learning_value(item)
        return cleaned
    if isinstance(value, list):
        return [_redact_learning_value(item) for item in value]
    if isinstance(value, str):
        value = re.sub(
            r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?|bearer\s+)[^\s,;]+",
            r"\1[REDACTED]",
            value,
        )
        value = re.sub(
            r"(?i)([a-z0-9_-]*token|authorization|cookie|api[_-]?key|signature|sig|password|passwd|secret|credential|jwt|session|auth|state|code)(\s*[:=]\s*)[^\s,;&]+",  # noqa: E501
            r"\1\2[REDACTED]",
            value,
        )
        return re.sub(
            r"(?i)([?&](?:[a-z0-9_-]*token|authorization|cookie|api[_-]?key|signature|sig|password|passwd|secret|credential|jwt|session|auth|state|code)=)[^&#\s]+",  # noqa: E501
            r"\1[REDACTED]",
            value,
        )
    return value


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
    for call_index, call in enumerate(tool_calls):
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
        output = str(_redact_learning_value(call.get("output") or "")).strip()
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
        if call.get("tool") == "replay_user_curl":
            try:
                curl_result = json.loads(output)
            except json.JSONDecodeError:
                continue
            status = curl_result.get("status")
            if not isinstance(status, int) or not 200 <= status < 300:
                continue
        evidence.append(
            {
                "call_index": call_index,
                "tool": call.get("tool"),
                "input": _bounded_input(
                    _redact_learning_value(call.get("input") or {})
                ),
                "output": output
                if len(output) <= _MAX_LEARNING_OUTPUT_CHARS
                else (output[:850] + "\n[...middle omitted...]\n" + output[-300:]),
            }
        )
    return _diverse_evidence(evidence)


def _validation_source_calls(
    evidence: list[dict], tool_calls: list[dict]
) -> list[dict]:
    """Retain full selected outputs privately for exact quote validation."""
    selected = {
        item.get("call_index")
        for item in evidence
        if isinstance(item.get("call_index"), int)
    }
    calls = []
    for call_index, call in enumerate(tool_calls):
        if call_index not in selected:
            continue
        calls.append(
            {
                key: call[key]
                for key in ("tool", "status", "provider", "reported_provider")
                if key in call
            }
            | {
                "call_index": call_index,
                "input": _redact_learning_value(call.get("input") or {}),
                "output": str(_redact_learning_value(call.get("output") or "")),
            }
        )
    return calls


def _learning_request_state(
    evidence: list[dict],
    user_statements: list[str] | None,
    source_calls: list[dict] | None = None,
):
    request_state = {
        "_learning_evidence": evidence,
        "_learning_user_statements": user_statements or [],
        "_learning_review": True,
        # Full successful outputs are validation-only. Keep them out of the LLM
        # prompt and database, but use them to ground quotes from compacted output.
        "_learning_source_calls": source_calls or [],
    }
    source_context = current_request_context.get(None)
    if source_context is not None:
        # Share request-local caches; the learning LLM still sees bounded excerpts.
        for key in ("_evidence_outputs", "_evidence_source_records"):
            cached = source_context.request_state.get(key)
            if isinstance(cached, dict) and cached:
                request_state[key] = cached
    return request_state


async def _review_learning(  # noqa: C901
    knowledge_agent: Any,
    agent_role: str,
    query: str,
    solution: str,
    evidence: list[dict],
    user_statements: list[str] | None = None,
    code_was_read: bool = False,
    shared_findings: list[dict] | None = None,
    source_calls: list[dict] | None = None,
) -> dict[str, Any]:
    query, solution = query[:2_000], solution[:4_000]
    learning_findings = _learning_shared_findings(shared_findings)
    context = AgentRunContext(
        request_state=_learning_request_state(evidence, user_statements, source_calls),
        tool_calls_log=[],
    )
    context_token = current_request_context.set(context)
    tracker, tracker_token = bind_token_tracker()
    hooks = LLMUsageAuditHooks()
    outcome = "review_failed"
    saved_count = 0
    approved_count = 0
    input_tokens = 0
    review_prompt = (
        "Review this investigation for durable domain, architecture, configuration, deployment, "
        "and authoritative-document facts that will help future investigations. Propose no more than "
        "three high-value distinct entries and three concise facts per entry. Use save_learning for new findings. "
        "If current source evidence appears to correct an existing approved learning, search for that "
        "learning and use refine_learning to update it in place only when the new evidence reasonably "
        "supports the correction. Treat old learnings as revisable hints, never as evidence. If the "
        "evidence is inconclusive, leave the approved learning unchanged and save a clearly scoped "
        "pending candidate when it is useful. Search only when a real conflict or correction is present. "
        "Treat durable user-authored claims as hypotheses. Reuse successful evidence already collected; "
        "if it does not establish a testable claim, make at most one targeted read-only source check when a "
        "relevant source is available. Do not repeat completed reads. If the claim cannot be checked or "
        "the source does not confirm it, preserve it as an explicitly user-reported inference for human "
        "review; a human may approve it without independent evidence. A user statement alone must never "
        "be described as source confirmation. "
        "Explain when_to_use reusable across investigations for each candidate. "
        "A fact must be supported by successful source evidence or explicitly attributed as a "
        "user-reported inference. Do not save transcripts, one-off values, live status as durable "
        "fact, or unsupported speculation. Cite exact source quotes and keep "
        "stable, successful HTTP/browser endpoints that expose reusable diagnostic data, "
        "including fields useful for comparing builds, fleets or environments. Record "
        "the stable host/path, when to fetch it, and which returned fields to compare; "
        "generalize one-off IDs and never retain signed URLs or credentials. Do not "
        "assume an endpoint works from its name alone: cite a successful read or "
        "authoritative source evidence. Approved learning URLs may be fetched when relevant. "
        "scope and uncertainty precise. Runtime schemas do not establish runtime behavior. "
        "Shared findings below are navigation summaries, not evidence; do not cite them as proof. "
        "If no reusable domain fact is supported, do not save anything.\n\n"
        f"Agent: {agent_role}\nQuestion:\n{query}\n\n"
        f"User-authored statements:\n{json.dumps(user_statements or [], ensure_ascii=False)}\n\n"
        f"Final answer:\n{solution}\n\n"
        f"Successful source evidence:\n{json.dumps(evidence, ensure_ascii=False)}\n\n"
        f"Shared finding index (not source evidence):\n{json.dumps(learning_findings, ensure_ascii=False)}"
    )
    try:
        try:
            await Runner.run(
                knowledge_agent,
                review_prompt,
                context=context,
                max_turns=10,
                hooks=hooks,
                run_config={"call_model_input_filter": compact_model_input},
            )
        except MaxTurnsExceeded:
            logger.warning(
                "[learning] domain review hit turn limit (10) for role=%s; running final save pass",
                agent_role,
            )
            save_only_tools = [
                tool
                for tool in getattr(knowledge_agent, "tools", [])
                if getattr(tool, "name", "") in {"save_learning", "refine_learning"}
            ]
            if save_only_tools and hasattr(knowledge_agent, "clone"):
                try:
                    await Runner.run(
                        knowledge_agent.clone(tools=save_only_tools),
                        review_prompt
                        + "\n\nTurn limit reached: make no further searches or reads. "
                        "Call save_learning / refine_learning now for any already-verified durable facts, or finish.",
                        context=context,
                        max_turns=2,
                        hooks=hooks,
                        run_config={"call_model_input_filter": compact_model_input},
                    )
                except MaxTurnsExceeded:
                    logger.warning(
                        "[learning] domain review final save pass also reached turn limit for role=%s",
                        agent_role,
                    )
        learning_results = [
            str(call.get("output") or "").strip()
            for call in context.tool_calls_log
            if call.get("tool") in {"save_learning", "refine_learning"}
        ]
        outcome = "no_fact_proposed"
        if learning_results:
            joined = " ".join(learning_results).lower()
            saved_count = sum(
                "learning saved" in item.lower() for item in learning_results
            )
            refined_count = sum(
                "refined in place" in item.lower() for item in learning_results
            )
            approved_count = sum(
                "approved by framework evidence review" in item.lower()
                or "refined in place" in item.lower()
                for item in learning_results
            )
            if refined_count:
                outcome = "refined"
            elif approved_count:
                outcome = "approved"
            elif "learning saved as pending" in joined:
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
        input_tokens = int(totals.get("total_input_tokens", 0) or 0)
        logger.info(
            "[learning] domain review completed outcome=%s tokens_in=%d tokens_out=%d",
            outcome,
            totals["total_input_tokens"],
            totals["total_output_tokens"],
        )
    except Exception:
        logger.exception("[learning] background domain review failed")
    finally:
        close_repository_session(context.request_state)
        clear_request_evidence_cache(context.request_state)
        context.tool_calls_log.clear()
        reset_token_tracker(tracker_token)
        current_request_context.reset(context_token)
    return {
        "outcome": outcome,
        "saved": saved_count,
        "approved": approved_count,
        "input_tokens": input_tokens,
    }


def review_historical_investigation(
    *,
    knowledge_agent: Any,
    agent_role: str,
    query: str,
    solution: str,
    tool_calls: list[dict],
    evidence_tools: set[str],
) -> dict[str, Any]:
    """Prefill from retained audit evidence without making fresh MCP calls."""
    evidence = _successful_evidence(tool_calls, evidence_tools)
    if not evidence:
        return {
            "outcome": "no_usable_evidence",
            "saved": 0,
            "approved": 0,
            "input_tokens": 0,
        }
    # Historical backfill is evidence-only: it can persist cited facts, but cannot
    # fetch fresh data or treat the historical answer as independent evidence.
    save_tool_agent = knowledge_agent.clone(
        tools=[tool for tool in knowledge_agent.tools if tool.name == "save_learning"]
    )
    return run_async(
        _review_learning(
            save_tool_agent,
            agent_role,
            str(_redact_learning_value(query)),
            str(_redact_learning_value(solution)),
            evidence,
            source_calls=_validation_source_calls(evidence, tool_calls),
        )
    )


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
    new_findings = [
        item for item in learning_findings if not item.get("carried_forward")
    ]
    if not evidence and not user_statements and not new_findings:
        logger.info(
            "[learning] review skipped: no new domain evidence, findings, or user statements"
        )
        return
    review = _review_learning(
        knowledge_agent,
        agent_role,
        query,
        solution,
        evidence,
        user_statements=user_statements or [],
        code_was_read=_has_pinned_code_read(evidence),
        shared_findings=learning_findings,
        source_calls=_validation_source_calls(evidence, tool_calls),
    )
    try:
        submit_async(review)
        logger.info(
            "[learning] background domain review scheduled: role=%s sources=%d",
            agent_role,
            len(evidence),
        )
    except Exception:
        review.close()
        logger.exception("[learning] could not schedule background domain review")
