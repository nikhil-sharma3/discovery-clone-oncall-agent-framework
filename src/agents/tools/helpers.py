from __future__ import annotations

import hashlib
import json

from src.agents.tools.secret_scratchpad import (
    redact_known_secrets,
    redact_sensitive_tree,
)
from src.llm.evidence_compaction import store_evidence
from src.llm.run_context import current_request_context


def fmt(data: dict | list, max_chars: int = 2000) -> str:
    """Compact JSON-like string for injecting API response data into tool messages.

    When the serialized payload exceeds ``max_chars`` inside an active request,
    the complete tokenized JSON is persisted in the conversation KV evidence
    store and its ``evidence_id`` is included in the truncation notice so
    agents can inspect omitted fields without re-calling the API.
    """
    text = json.dumps(data, default=str, ensure_ascii=False)
    if len(text) <= max_chars:
        return text

    context = current_request_context.get(None)
    if context is not None:
        state = context.request_state
        tokenized = redact_sensitive_tree(data, state, "api")
        safe_text = str(
            redact_known_secrets(
                json.dumps(tokenized, default=str, ensure_ascii=False),
                state,
            )
        )
        evidence_id = (
            "api:"
            + hashlib.sha256(safe_text.encode("utf-8", errors="replace")).hexdigest()[
                :16
            ]
        )
        stored_eid = store_evidence(
            state,
            evidence_id,
            safe_text,
            source_tool="api_tool",
            summary=f"API response ({len(safe_text):,} chars)",
            content_type="json",
        )
        if stored_eid:
            return (
                safe_text[:max_chars]
                + f" ... (truncated; full response stored as evidence_id={stored_eid}; "
                "use process_investigation_evidence, read_investigation_evidence, or run_local_python)"
            )
        return safe_text[:max_chars] + " ... (truncated)"

    return text[:max_chars] + " ... (truncated)"
