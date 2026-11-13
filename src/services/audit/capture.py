"""Bound exported audit previews without changing investigation evidence."""

import json

from src.agents.investigation import failed_call
from src.services.llm.token_tracker import capture_debug_value
from src.settings import setting


def compact_tool_calls(calls: list[dict], *, mode: str | None = None) -> tuple[list[dict], dict]:
    mode = (mode or setting("AUDIT_CAPTURE_MODE", "compact")).lower()
    mode = mode if mode in {"compact", "full", "off"} else "compact"
    selected = calls if len(calls) <= 100 else calls[:50] + calls[-50:]
    budget, used, entries = 32768, 0, []
    for call in selected:
        entry = {key: call[key] for key in ("tool", "internal", "dedup", "original_output_chars") if key in call}
        entry["success"] = not failed_call(call)
        for field in ("input", "output"):
            value = call.get(field)
            limit = min(budget - used, 8192 if mode == "full" else (1024 if field == "output" else 512))
            captured = None if mode == "off" or limit < 128 else capture_debug_value(value, limit)
            entry[field] = captured
            if captured is not None:
                used += len(json.dumps(captured, ensure_ascii=False, default=str))
        if isinstance(call.get("output"), str):
            entry["original_output_chars"] = len(call["output"])
        entries.append(entry)
    return entries, {
        "mode": mode,
        "tool_calls_total": len(calls),
        "tool_calls_shown": len(entries),
        "tool_payload_chars": used,
        "tool_payload_limit": budget,
    }
