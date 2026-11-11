from __future__ import annotations

from src.agents.prompts import strip_tool_limits
from src.llm.progress import ProgressCallback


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

        # Service agents already produce Markdown. Preserve verified findings and
        # citations without another model request or resending MCP schemas.
        return strip_tool_limits(draft_answer).strip()
