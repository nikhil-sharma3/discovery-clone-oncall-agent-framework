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

_NO_LEARNING_MARKERS = (
    "no_relevant_learnings",
    "no relevant learning",
    "no approved learning",
    "no approved debugging knowledge entries",
    "no approved knowledge entries",
    "nothing relevant",
)


def _successful_evidence(tool_calls: list[dict], evidence_tools: set[str]) -> list[dict]:
    evidence = []
    for call in tool_calls:
        if call.get("tool") not in evidence_tools:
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


def _confirms_no_similar_learning(text: str, tool_calls: list[dict]) -> bool:
    searches = [call for call in tool_calls if call.get("tool") == "search_knowledge"]
    if len(searches) != 1:
        return False
    output = str(searches[0].get("output") or "").strip().lower()
    if not output or output.startswith(("error:", "tool error")):
        return False
    if "learning_id:" in output:
        return False
    if not any(marker in output for marker in _NO_LEARNING_MARKERS):
        return False
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _NO_LEARNING_MARKERS)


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
        search = await Runner.run(
            knowledge_agent,
            (
                "Search approved learnings for findings similar to this completed "
                "investigation. Call search_knowledge exactly once with 2-4 focused "
                "query variations. Do not use Rovo and do not save anything. Reply "
                "exactly NO_RELEVANT_LEARNINGS when none matches.\n\n"
                f"Agent: {agent_role}\nUser question:\n{query}\n\n"
                f"Solution:\n{solution}"
            ),
            context=context,
            max_turns=3,
            hooks=hooks,
        )
        search_text = str(search.final_output or "").strip()
        if not _confirms_no_similar_learning(search_text, context.tool_calls_log):
            logger.info("[learning] similar or inconclusive result; skipping save")
            return

        await Runner.run(
            knowledge_agent,
            (
                "The approved-learning search confirmed there is no similar "
                "learning. Decide whether this investigation established a concrete, "
                "reusable hard fact directly supported by the supplied source evidence. Propose at most three short facts "
                "with only the source excerpts needed to establish them; never save the investigation transcript. "
                "No assumptions "
                "or inferred root causes. Cite each fact with an exact quote and its tool name. If so, "
                "call save_learning exactly once. Otherwise do not call it. Do not "
                "search again and never save blocked investigations, one-off query "
                "results, tool failures, or hedge-only conclusions.\n\n"
                f"Agent: {agent_role}\nUser question:\n{query}\n\n"
                f"Solution:\n{solution}\n\n"
                f"Evidence:\n{json.dumps(evidence, ensure_ascii=False)}"
            ),
            context=context,
            max_turns=3,
            hooks=hooks,
        )
        totals = tracker.get_totals()
        logger.info(
            "[learning] background review completed tokens_in=%d tokens_out=%d",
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
        return
    review = _review_learning(knowledge_agent, agent_role, query, solution, evidence)
    try:
        submit_async(review)
    except Exception:
        review.close()
        logger.exception("[learning] could not schedule background review")
