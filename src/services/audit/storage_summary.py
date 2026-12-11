"""Small DB-only audit summaries. Runtime playground evidence stays unchanged."""

import json


def bounded_text(value, max_bytes):
    text = str(value or "")
    if len(text.encode()) <= max_bytes:
        return text
    marker = "…[shortened for storage]"
    return (
        text.encode()[: max_bytes - len(marker.encode())].decode(errors="ignore")
        + marker
    )


def storage_metadata(metadata):
    # Store scalar usage only; never prompts, reasoning, responses or tool schemas.
    for call in metadata["llm_requests"]:
        for key in ("model", "service", "response_id", "status"):
            if call.get(key) is not None:
                call[key] = bounded_text(call[key], 160)
        usage = call.get("raw_usage")
        call["raw_usage"] = (
            {
                key: usage[key]
                for key in ("input_tokens", "output_tokens", "total_tokens")
                if isinstance(usage.get(key), (int, float))
            }
            if isinstance(usage, dict)
            else {}
        )
    while (
        len(json.dumps(metadata, ensure_ascii=False, default=str).encode())
        > 16 * 1024 - 128
    ):
        if metadata["llm_requests"]:
            metadata["llm_requests"].pop(len(metadata["llm_requests"]) // 2)
        elif metadata["tool_calls"]:
            metadata["tool_calls"].pop(len(metadata["tool_calls"]) // 2)
        else:
            metadata["verifications"] = []
            break
    metadata["llm_requests_stored"] = len(metadata["llm_requests"])
    metadata["tool_calls_stored"] = len(metadata["tool_calls"])
    return metadata
