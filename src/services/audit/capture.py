"""Bound exported audit previews without changing investigation evidence."""

import json
from typing import Any

from src.agents.investigation import failed_call
from src.services.llm.token_tracker import capture_debug_value
from src.settings import setting

_COMPACT_BUDGET = 32_768
_COMPACT_FAILURE_BUDGET = 24_576
_FULL_BUDGET = 262_144
_FULL_FAILURE_BUDGET = 65_536


def compact_tool_calls(
    calls: list[dict], *, mode: str | None = None
) -> tuple[list[dict], dict]:
    mode = (mode or setting("AUDIT_CAPTURE_MODE", "compact")).lower()
    mode = mode if mode in {"compact", "full", "off"} else "compact"
    failed_indices = {index for index, call in enumerate(calls) if failed_call(call)}
    selected_indices = (
        set(range(len(calls)))
        if len(calls) <= 100
        else set(range(50)) | set(range(len(calls) - 50, len(calls)))
    )
    selected_indices.update(failed_indices)
    selected = [(index, calls[index]) for index in sorted(selected_indices)]
    budget = _FULL_BUDGET if mode == "full" else _COMPACT_BUDGET
    failure_budget = _FULL_FAILURE_BUDGET if mode == "full" else _COMPACT_FAILURE_BUDGET
    used, entries = 0, []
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
                per_field_cap = (
                    8192 if mode == "full" else (1024 if field == "output" else 512)
                )
                limit = min(remaining, per_field_cap)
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
