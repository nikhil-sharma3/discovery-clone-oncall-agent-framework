"""Bounded DB-only audit summaries. Runtime playground evidence stays unchanged."""

import json

_MAX_METADATA_BYTES = 64 * 1024 - 128
_SHORTEN_MARKER = "…[shortened for storage]"


def bounded_text(value, max_bytes):
    text = str(value or "")
    if max_bytes <= 0:
        return ""
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    marker_bytes = _SHORTEN_MARKER.encode("utf-8")
    if max_bytes <= len(marker_bytes):
        return marker_bytes[:max_bytes].decode("utf-8", errors="ignore")
    return (
        text.encode("utf-8")[: max_bytes - len(marker_bytes)].decode(
            "utf-8", errors="ignore"
        )
        + _SHORTEN_MARKER
    )


def _encoded_size(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))


def _compact_raw_usage(usage) -> dict:
    if not isinstance(usage, dict):
        return {}
    compact = {
        key: usage[key]
        for key in ("input_tokens", "output_tokens", "total_tokens")
        if isinstance(usage.get(key), (int, float))
    }
    details = usage.get("input_tokens_details")
    if isinstance(details, dict):
        cached = details.get("cached_tokens")
        if not isinstance(cached, (int, float)):
            cached = details.get("cached_read_tokens")
        write_details = details.get("cache_write_tokens_details")
        cache_write = None
        if isinstance(write_details, dict):
            w30 = write_details.get("ttl_30m_tokens")
            w12 = write_details.get("ttl_12h_tokens")
            if isinstance(w30, (int, float)) or isinstance(w12, (int, float)):
                total_w = int(w30 or 0) + int(w12 or 0)
                if total_w > 0:
                    cache_write = total_w
        if cache_write is None:
            for key in ("cache_write_tokens", "cached_write_tokens"):
                val = details.get(key)
                if isinstance(val, (int, float)):
                    cache_write = val
                    break
        compact_details = {}
        if isinstance(cached, (int, float)):
            compact_details["cached_tokens"] = cached
        if isinstance(cache_write, (int, float)):
            compact_details["cache_write_tokens"] = cache_write
        if compact_details:
            compact["input_tokens_details"] = compact_details
    return compact


def _trim_tool_field(tool_calls: list[dict], field: str) -> int:
    candidates = [
        idx
        for idx, call in enumerate(tool_calls)
        if isinstance(call, dict) and call.get(field) is not None
    ]
    if not candidates:
        return 0
    # Drop the largest preview first so short, high-signal errors stay visible.
    target_idx = max(
        candidates,
        key=lambda idx: len(str(tool_calls[idx].get(field) or "")),
    )
    tool_calls[target_idx].pop(field, None)
    return 1


def storage_metadata(metadata):
    # Store scalar usage, cache counts, and scrubbed failure previews; never prompts/reasoning/schemas.
    llm_requests = metadata.setdefault("llm_requests", [])
    tool_calls = metadata.setdefault("tool_calls", [])
    for call in llm_requests:
        if not isinstance(call, dict):
            continue
        for key in ("model", "service", "response_id", "status", "task_id"):
            if call.get(key) is not None:
                call[key] = bounded_text(call[key], 160)
        if call.get("error") is not None:
            call["error"] = bounded_text(call["error"], 256)
        tools_called = call.get("tools_called")
        if isinstance(tools_called, list):
            clean_tools = [
                bounded_text(name, 120)
                for name in tools_called[:20]
                if isinstance(name, str) and name
            ]
            if clean_tools:
                call["tools_called"] = clean_tools
            else:
                call.pop("tools_called", None)
        call["raw_usage"] = _compact_raw_usage(call.get("raw_usage"))
    if metadata.get("error") is not None:
        metadata["error"] = bounded_text(metadata["error"], 300)

    failure_outputs_trimmed = 0
    while _encoded_size(metadata) > _MAX_METADATA_BYTES:
        if _trim_tool_field(tool_calls, "input"):
            continue
        if _trim_tool_field(tool_calls, "output"):
            failure_outputs_trimmed += 1
            continue
        if any(isinstance(c, dict) and "tools_called" in c for c in llm_requests):
            for c in llm_requests:
                if isinstance(c, dict):
                    c.pop("tools_called", None)
            continue
        if any(isinstance(c, dict) and "error" in c for c in llm_requests):
            for c in llm_requests:
                if isinstance(c, dict):
                    c.pop("error", None)
            continue
        if metadata.get("verifications"):
            metadata["verifications"] = []
        elif metadata.get("error"):
            metadata["error"] = bounded_text(metadata["error"], 64)
            if _encoded_size(metadata) > _MAX_METADATA_BYTES:
                metadata.pop("error", None)
        elif metadata.get("audit_capture"):
            metadata.pop("audit_capture", None)
        elif llm_requests:
            llm_requests.pop(len(llm_requests) // 2)
        elif tool_calls:
            tool_calls.pop(len(tool_calls) // 2)
        else:
            break
    metadata["llm_requests_stored"] = len(llm_requests)
    metadata["tool_calls_stored"] = len(tool_calls)
    if failure_outputs_trimmed:
        metadata["tool_failure_outputs_trimmed"] = failure_outputs_trimmed
    return metadata
