from __future__ import annotations

import json
import logging
from typing import Any

from src.agents.tools.knowledge_prompts import LEARNING_JUDGE_PROMPT

logger = logging.getLogger(__name__)

MIN_LEARNING_CONTENT_CHARS = 250


def evaluate_learning_quality(
    llm: Any,
    title: str,
    content: str,
    when_to_use: str = "",
    *,
    model_id: str,
) -> tuple[bool, str]:
    if len(content or "") < MIN_LEARNING_CONTENT_CHARS:
        return False, (
            f"content too short ({len(content or '')} chars; "
            f"min {MIN_LEARNING_CONTENT_CHARS})"
        )
    if llm is None:
        return True, "no LLM configured; deferred to human review"

    payload = json.dumps(
        {
            "title": title or "",
            "when_to_use": when_to_use or "",
            "content": content or "",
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
        logger.warning("[save_learning] judge failed (allowing): %s", exc)
        return True, f"judge error (allowing): {exc}"

    decision = str(result.get("decision") or "").lower().strip()
    reason = str(result.get("reason") or "").strip() or "(no reason)"
    if decision == "approve":
        return True, reason
    if decision == "reject":
        return False, reason
    return False, f"judge returned unknown decision: {decision!r}"
