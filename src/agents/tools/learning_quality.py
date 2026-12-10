from __future__ import annotations

import json
import logging
from typing import Any

from src.agents.tools.knowledge_prompts import LEARNING_JUDGE_PROMPT

logger = logging.getLogger(__name__)

MIN_LEARNING_CONTENT_CHARS = 20


def evaluate_learning_quality(
    llm: Any,
    title: str,
    content: str,
    when_to_use: str = "",
    *,
    model_id: str,
    category: str = "knowledge",
) -> tuple[bool, str]:
    decision, reason = evaluate_learning_assessment(
        llm,
        title,
        content,
        when_to_use,
        model_id=model_id,
        category=category,
    )
    return decision == "verified", reason


def evaluate_learning_assessment(
    llm: Any,
    title: str,
    content: str,
    when_to_use: str = "",
    *,
    model_id: str,
    category: str = "knowledge",
    comparison_learning: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Return verified, pending, or reject plus the judge's evidence assessment."""
    if len(content or "") < MIN_LEARNING_CONTENT_CHARS:
        return "reject", (
            f"content too short ({len(content or '')} chars; "
            f"min {MIN_LEARNING_CONTENT_CHARS})"
        )
    if llm is None:
        return "pending", "factual-support judge unavailable; human review required"

    payload = json.dumps(
        {
            "title": title or "",
            "when_to_use": when_to_use or "",
            "content": content or "",
            "category": category,
            "existing_approved_learning": comparison_learning,
        },
        ensure_ascii=False,
    )
    try:
        result = llm.json_response(
            system_prompt=LEARNING_JUDGE_PROMPT,
            user_prompt=payload,
            model=model_id,
            service="learning_judge",
            raise_errors=True,
        )
    except Exception as exc:
        logger.warning(
            "[save_learning] factual-support judge failed; keeping proposal pending: %s",
            type(exc).__name__,
        )
        return "pending", "factual-support judge failed; human review required"

    if not isinstance(result, dict):
        return (
            "pending",
            "factual-support judge returned an invalid result; human review required",
        )
    decision = str(result.get("decision") or "").lower().strip()
    reason = str(result.get("reason") or "").strip() or "(no reason)"
    if decision in {"verified", "pending", "reject"}:
        return decision, reason
    # Accept the former judge response during rolling deployments.
    if decision == "approve":
        return "verified", reason
    return (
        "pending",
        f"judge returned unknown decision: {decision!r}; human review required",
    )
