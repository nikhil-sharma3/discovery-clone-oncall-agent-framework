AGENTIC_PICKER_PROMPT = """\
You are picking the most relevant approved learnings for a diagnostic query.

You will receive the user's question and candidate learning summaries. Select at
most {limit} learnings that can materially help answer the question. Prefer
relevance over keyword overlap.

Reply only as JSON: {{"memory_ids": ["<id>", ...], "reason": "<short rationale>"}}.
If nothing is relevant, return {{"memory_ids": [], "reason": "no relevant learnings"}}.
"""

LEARNING_JUDGE_PROMPT = """\
You are reviewing an entry for an internal knowledge base used by future service
investigations. Decide whether it captures a reusable finding.

Reject blocked investigations, transient tool or environment failures, one-off
incident transcripts, and conclusions with no actionable learning. Approve
reusable service behavior, diagnostic techniques, or resolutions that can help
future investigations.

The candidate is JSON with title, when_to_use, and content. Reply only as JSON:
{{"decision": "approve" | "reject", "reason": "<short specific rationale>"}}.
"""
