"""Bound exported audit previews without changing investigation evidence."""

import json
from typing import Any

from src.agents.investigation import failed_call
from src.services.llm.token_tracker import capture_debug_value
from src.settings import setting


def compact_tool_calls(
    calls: list[dict], *, mode: str | None = None
) -> tuple[list[dict], dict]:
    mode = (mode or setting("AUDIT_CAPTURE_MODE", "compact")).lower()
    mode = mode if mode in {"compact", "full", "off"} else "compact"
    # Failures are the most useful part of an audit when a tool call did not
    # work. Keep every failed call, including failures between the first and
    # last 50 calls, and reserve payload space for their messages first.
    failed_indices = {index for index, call in enumerate(calls) if failed_call(call)}
    selected_indices = (
        set(range(len(calls)))
        if len(calls) <= 100
        else set(range(50)) | set(range(len(calls) - 50, len(calls)))
    )
    selected_indices.update(failed_indices)
    selected = [(index, calls[index]) for index in sorted(selected_indices)]
    budget, failure_budget, used, entries = 32768, 24576, 0, []
    captured_failures: dict[int, Any] = {}
    if failed_indices:
        remaining_failures = sorted(failed_indices)
        for position, index in enumerate(remaining_failures):
            output = calls[index].get("output")
            remaining_slots = len(remaining_failures) - position
            available = failure_budget - used
            limit = min(8192, max(128, available // remaining_slots))
            captured = capture_debug_value(output, limit)
            serialized_size = len(json.dumps(captured, ensure_ascii=False, default=str))
            # JSON quoting can make the serialized form slightly larger than
            # the requested capture limit; the per-message budget stays hard.
            if serialized_size > available >= 128:
                captured = capture_debug_value(output, max(128, available - 128))
                serialized_size = len(
                    json.dumps(captured, ensure_ascii=False, default=str)
                )
            captured_failures[index] = captured
            used += min(serialized_size, available)

    failure_used = used
    for index, call in selected:
        entry = {
            key: call[key]
            for key in (
                "tool",
                "task_id",
                "delegate_role",
                "duration_ms",
                "internal",
                "dedup",
                "original_output_chars",
            )
            if key in call
        }
        is_failure = index in failed_indices
        entry["success"] = not is_failure
        for field in ("input", "output"):
            value = call.get(field)
            if is_failure and field == "output":
                captured = captured_failures.get(index)
            else:
                remaining = budget - used
                limit = min(
                    remaining,
                    8192 if mode == "full" else (1024 if field == "output" else 512),
                )
                captured = (
                    None
                    if mode == "off" or limit < 128
                    else capture_debug_value(value, limit)
                )
            entry[field] = captured
            if captured is not None and not (is_failure and field == "output"):
                used += len(json.dumps(captured, ensure_ascii=False, default=str))
        if isinstance(call.get("output"), str):
            entry["original_output_chars"] = len(call["output"])
        entries.append(entry)
    return entries, {
        "mode": mode,
        "tool_calls_total": len(calls),
        "tool_calls_shown": len(entries),
        "tool_failure_calls_total": len(failed_indices),
        "tool_failure_calls_shown": sum(
            index in failed_indices for index, _ in selected
        ),
        "tool_failure_payload_chars": failure_used,
        "tool_payload_chars": min(budget, used),
        "tool_payload_limit": budget,
    }
