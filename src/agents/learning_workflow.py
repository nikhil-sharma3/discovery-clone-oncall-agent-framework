from __future__ import annotations

import json
import logging
from typing import Any

from agents import Runner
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


def _successful_evidence(tool_calls: list[dict], evidence_tools: set[str]) -> list[dict]:
    evidence = []
    for call in tool_calls:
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
                "input": call.get("input") or {},
                "output": output[:2_000],
            }
        )
    return evidence[-8:]


async def _review_learning(
    knowledge_agent: Any,
    agent_role: str,
    query: str,
    solution: str,
    evidence: list[dict],
) -> None:
    query, solution = query[:2000], solution[:4000]
    context = AgentRunContext(request_state={"_learning_evidence": evidence}, tool_calls_log=[])
    context_token = current_request_context.set(context)
    tracker, tracker_token = bind_token_tracker()
    hooks = LLMUsageAuditHooks()
    try:
        await Runner.run(
            knowledge_agent,
            (
                "Extract up to three concise, reusable investigation facts directly "
                "established by successful source evidence. Learning is query-type "
                "agnostic, but prefer information that will make future investigations "
                "faster: service/deployment/pipeline/resource names and mappings; "
                "working query syntax, label names and diagnostic patterns; code-based "
                "architecture and dependency facts; and important, authoritative "
                "document references with their purpose and freshness. Do not save "
                "transient outcomes such as a deployment's current status, a metric "
                "value, a flag's current variation, or a one-time incident result. "
                "If such a result revealed a reusable identifier, query, code path, "
                "or document, save that reusable clue instead of the volatile value. "
                "Propose at most three short facts "
                "with only the source excerpts needed to establish them; never save the investigation transcript. "
                "No assumptions "
                "or inferred root causes. Cite each fact with an exact quote and its tool name. If so, "
                "call save_learning exactly once. A blocked or incomplete investigation "
                "may still have established independent facts; save only those facts, "
                "never the unresolved conclusion. Otherwise do not call save_learning. "
                "Do not search again or save tool failures, transient runtime values, "
                "assumptions, or hedge-only "
                "conclusions. Do not search documentation or call other tools; exact "
                "duplicate facts are checked safely by save_learning.\n\n"
                f"Agent: {agent_role}\nUser question:\n{query}\n\n"
                f"Solution:\n{solution}\n\n"
                f"Evidence:\n{json.dumps(evidence, ensure_ascii=False)}"
            ),
            context=context,
            max_turns=3,
            hooks=hooks,
        )
        save_results = [
            str(call.get("output") or "").strip()
            for call in context.tool_calls_log
            if call.get("tool") == "save_learning"
        ]
        totals = tracker.get_totals()
        logger.info(
            "[learning] background review completed outcome=%s tokens_in=%d tokens_out=%d",
            "proposal_attempted" if save_results else "no_fact_proposed",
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
