"""Shared prompts for investigation, verification, and response formatting."""

from __future__ import annotations

import re

SOURCE_FRESHNESS_RULES = (
    "Authority & freshness: prefer the cloned repository's configured default/deployed "
    "branch over stale documents or summaries for checked-in implementation and config defaults, "
    "and prefer live EKS, LaunchDarkly, log, and metric evidence over documents for current "
    "runtime state. Treat documents older than a year as historical background unless corroborated. "
    "Use approved learnings as helpful leads, verifying revision-sensitive or live facts against "
    "current sources. For Slack links, read the supplied message/thread directly (including attached "
    "files when relevant) without modifying Slack state."
)

ANSWER_STYLE = (
    "Answer the user's question directly and clearly, matching response depth to the "
    "complexity of the question. Use compact tables for multi-environment, version, or "
    "before/after comparisons, followed by concise caveats attached only to the affected "
    "claim. Omit internal narration, repeated disclaimers, and raw internal tool names "
    "(unless the user explicitly asks which tools were used). Ground every metric, config "
    "key, flag variation, deployment version, commit SHA, and URL in retrieved evidence—never "
    "invent facts or links. Preserve partial findings and clearly distinguish confirmed facts "
    "from reasoned inferences."
)

SHARED_VERIFICATION_RULES = (
    SOURCE_FRESHNESS_RULES
    + "\n\n"
    + """\
Audit whether the draft accurately answers the user's question based on the gathered
evidence. Focus on hard-fact accuracy—not stylistic nitpicks or bureaucratic completeness:

1. **Hard-fact grounding (strict):** Reject any fabricated metric, config key, commit SHA,
   URL, or claim directly contradicted by retrieved tool/code/runtime evidence.
2. **Reasoned inferences & heuristic proxies (permissive):** Accept well-reasoned
   inferences clearly labeled as inferences, and accept best-effort service-wide or
   fleet-level heuristic/sizing estimates (with smoothing, outlier filtering, and a concise
   proxy limitation) whenever exact per-pod or all-call instrumentation is unavailable.
3. **Proportional evidence:** Successful tool reads gathered by CORE or teammates are valid
   evidence. Do not demand live cluster/metric checks when code or config already answers
   an implementation question, do not demand SDK adoption proof for a LaunchDarkly rule
   selection, and do not reject a supported answer merely because an optional checklist item
   remained open or research budget ran out.
4. **Targeted follow-ups only:** Only request follow-up reads (at most TWO precise calls)
   when a specific unverified override, target, or discrepancy would materially change the
   answer.

Reply only as JSON: {"is_correct": true/false,
"status": "complete"/"continue"/"blocked"/"needs_clarification",
"blocker": "specific blocker or clarification needed, otherwise empty",
"issues": ["material factual gap or correction"],
"next_investigations": ["specific tool read"], "summary": "brief assessment"}.
"""
)

CORRECTION_TEMPLATE = (
    """\
Update the draft using the available evidence or at most the targeted checks below.
Gaps:
{issues}
Checks:
{next_investigations}
Verifier: {summary}
Return an updated JSON draft; if a source limit remains, state it concisely.
"""
    + "\n"
    + ANSWER_STYLE
)

_TOOL_LIMITS_RE = re.compile(r"<tool_limits>.*?</tool_limits>\s*", re.DOTALL)


def strip_tool_limits(text: str) -> str:
    if not text:
        return text
    if not _TOOL_LIMITS_RE.search(text):
        return text
    return _TOOL_LIMITS_RE.sub("", text).rstrip() + (
        "\n" if text.endswith("\n") else ""
    )
