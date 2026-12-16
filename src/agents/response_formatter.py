from __future__ import annotations

import json
import re
from collections.abc import Iterable

from src.agents.prompts import strip_tool_limits
from src.llm.progress import ProgressCallback


def parse_response_envelope(text: str) -> dict | None:
    """Find a valid draft envelope even when the model adds prose or JSON snippets."""
    decoder = json.JSONDecoder(strict=False)
    for source in _response_candidates(text):
        envelope = _find_draft_envelope(source, decoder)
        if envelope is not None:
            return envelope
    return None


def _response_candidates(text: str) -> list[str]:
    candidates = [text]
    # Some provider responses wrap the JSON payload as a JSON string. Decode
    # that transport layer before looking for the actual draft envelope.
    candidate = text.strip()
    for _ in range(2):
        try:
            decoded = json.loads(candidate, strict=False)
        except json.JSONDecodeError:
            break
        if not isinstance(decoded, str):
            break
        candidate = decoded.strip()
        candidates.append(candidate)
    return candidates


def _find_draft_envelope(source: str, decoder: json.JSONDecoder) -> dict | None:
    for index, char in enumerate(source):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(source[index:])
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
        internal_tool_names: Iterable[str] = (),
    ) -> str:
        if not draft_answer:
            return draft_answer

        envelope = parse_response_envelope(draft_answer)
        if envelope and envelope["draft"].strip():
            draft_answer = envelope["draft"].strip()

        # Service agents already produce Markdown. Preserve verified findings and
        # citations without another model request or resending MCP schemas.
        formatted = strip_tool_limits(draft_answer).strip()
        if not _explicitly_requests_tool_names(query):
            formatted = _remove_raw_tool_citation_lines(
                formatted, set(internal_tool_names)
            )
        if (request_state or {}).get("team") == "identity":
            formatted = _identity_oncall_heading(formatted)
        return formatted


_TOOL_CITATION_LABEL = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:evidence|sources?)\s*:?\s*(.*?)\s*(?:\*\*)?\s*$",
    re.IGNORECASE,
)

_ONCALL_HEADING = re.compile(
    r"(?im)^([ \t]*(?:#{1,6}[ \t]*)?)(?:\*\*CORE ON-CALL\*\*|CORE ON-CALL)[ \t]*$"
)


def _explicitly_requests_tool_names(query: str) -> bool:
    return bool(
        re.search(
            r"\b(?:which|what|list|show|name)\s+(?:the\s+)?(?:tools?|apis?)\b|"
            r"\btool\s+names?\b|\bwhich\s+tool\s+calls?\b",
            query,
            re.IGNORECASE,
        )
    )


def _remove_raw_tool_citation_lines(answer: str, tool_names: set[str]) -> str:
    if not tool_names:
        return answer

    kept_lines = []
    for line in answer.splitlines():
        match = _TOOL_CITATION_LABEL.match(line)
        if not match:
            kept_lines.append(line)
            continue

        entries = [
            entry.strip().strip("`*_.,;: ") for entry in match.group(1).split(",")
        ]
        if entries and all(entry in tool_names for entry in entries):
            continue
        kept_lines.append(line)
    return "\n".join(kept_lines).strip()


def _identity_oncall_heading(answer: str) -> str:
    """Keep a generated Identity response from self-labeling as CORE."""

    def replace(match: re.Match[str]) -> str:
        label = "**IDENTITY ON-CALL**" if "**" in match.group(0) else "IDENTITY ON-CALL"
        return match.group(1) + label

    return _ONCALL_HEADING.sub(replace, answer)
