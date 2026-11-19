from __future__ import annotations

import json

from src.agents.prompts import strip_tool_limits
from src.llm.progress import ProgressCallback


def parse_response_envelope(text: str) -> dict | None:
    """Find a valid draft envelope even when the model adds prose or JSON snippets."""
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and isinstance(value.get("draft"), str):
            return value
    return None


class ResponseFormatter:
    """Deterministic Markdown cleanup; no model, tools or agent instance."""

    def format_answer(
        self,
        query: str,
        draft_answer: str,
        request_state: dict | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> str:
        if not draft_answer:
            return draft_answer

        envelope = parse_response_envelope(draft_answer)
        if envelope and envelope["draft"].strip():
            draft_answer = envelope["draft"].strip()

        # Service agents already produce Markdown. Preserve verified findings and
        # citations without another model request or resending MCP schemas.
        return strip_tool_limits(draft_answer).strip()
