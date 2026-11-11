"""Chunking and summarization for database schema documents."""

import re
import logging
from typing import Any, List, Callable, Optional

from src.config import DEFAULT_MODEL_ID
from src.llm.openai_client import extract_response_text
from src.services.core.native_sql_prompts import build_chunk_summary_prompt

logger = logging.getLogger(__name__)

_SUMMARY_PREFIXES = (
    "## Chunk",
    "### Table:",
    "### Entity ID",
    "- If the user provides",
    "- OneToMany:",
    "- ManyToOne:",
    "- OneToOne:",
)


def extract_chunk_summary(chunk: str) -> str:
    """Extract a rule-based, embedding-friendly schema summary."""
    summary_lines = []
    for line in chunk.splitlines():
        stripped = line.strip()
        is_description = (
            "description:" in stripped.lower()
            and not stripped.startswith("- name:")
        )
        if (
            stripped.startswith(_SUMMARY_PREFIXES)
            or is_description
            or "common_filters:" in stripped
        ):
            summary_lines.append(stripped)
    return "\n".join(summary_lines)


def split_schema_chunks(text: str) -> List[str]:
    """Return the schema-authored ``## Chunk`` sections without alteration.

    Accepts both authored forms: ``## Chunk 1: Title`` (space) and
    ``## Chunk: title`` (colon). Matching only on a trailing space silently
    collapsed large schema files into one chunk, because those files
    use the colon form.
    """
    if not text.strip():
        return []

    chunks = [
        c.strip() for c in re.split(r"(?=\n## Chunk[ :])", "\n" + text) if c.strip()
    ]
    return chunks


def generate_chunk_summary_llm(
    chunk: str,
    llm_service: Any,
    model_id: str = DEFAULT_MODEL_ID,
) -> str:
    """Generate a semantic summary using the configured Responses client."""
    try:
        prompt = build_chunk_summary_prompt(chunk)
        chunk_system_prompt = (
            "You are a database schema analyst. Produce a concise natural-language "
            "summary of the schema chunk provided in the user message. Reply with "
            "the summary only — no preamble, no Markdown."
        )
        response = llm_service.create_response(
            model=model_id,
            service="schema_summary",
            max_output_tokens=2048,
            instructions=chunk_system_prompt,
            input=prompt,
            top_p=0.1,
            reasoning={"effort": "none"},
        )
        response_content = extract_response_text(response)
        summary = response_content.strip()
        if not summary:
            return extract_chunk_summary(chunk)
        logger.debug("[native_sql] Generated LLM chunk summary: %s", summary[:100])
        return summary

    except Exception as e:
        logger.warning("[native_sql] LLM chunk summary failed, using rule-based: %s", e)
        return extract_chunk_summary(chunk)


def create_chunk_summary_func(
    llm_service: Optional[Any] = None,
    model_id: str = DEFAULT_MODEL_ID,
) -> Callable[[str], str]:
    if llm_service:
        def llm_summary_func(chunk: str) -> str:
            return generate_chunk_summary_llm(
                chunk=chunk,
                llm_service=llm_service,
                model_id=model_id,
            )
        return llm_summary_func
    else:
        def rule_summary_func(chunk: str) -> str:
            return extract_chunk_summary(chunk)
        return rule_summary_func
