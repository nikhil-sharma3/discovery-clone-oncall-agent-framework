"""Compact old tool payloads without deleting calls, evidence or recent results."""

from __future__ import annotations

import json

from agents.run_config import ModelInputData


def compact_model_input(data):
    run = data.context
    if hasattr(run, "context"):
        run = run.context
    if run is None or not hasattr(run, "request_state"):
        return data.model_data
    items = data.model_data.input
    outputs = [
        (index, item)
        for index, item in enumerate(items)
        if isinstance(item, dict) and item.get("type") == "function_call_output" and isinstance(item.get("output"), str)
    ]
    if sum(len(item["output"]) for _, item in outputs) <= 24_000:
        return data.model_data
    # Only agents with the cache reader can receive compacted result references.
    if not any(getattr(tool, "name", "") == "read_investigation_evidence" for tool in data.agent.tools):
        return data.model_data
    compacted = list(items)
    saved = 0
    cache = run.request_state.setdefault("_evidence_outputs", {})
    for index, item in outputs[:-8]:
        output = item["output"]
        if len(output) <= 1600:
            continue
        key = item.get("call_id")
        if not key:
            continue
        cache[key] = output
        excerpt = (
            f"[Older result excerpt; full evidence_id={key}. Retrieve exact content with "
            "read_investigation_evidence; omitted content is not absence.]\n"
            + output[:900]
            + "\n[… omitted …]\n"
            + output[-350:]
        )
        compacted[index] = {**item, "output": excerpt}
        saved += len(output) - len(excerpt)
    if saved:
        run.request_state.setdefault("trace", []).append({"event": "evidence_compacted", "characters_saved": saved})
    return ModelInputData(input=compacted, instructions=data.model_data.instructions)


def evidence_slice(state: dict, evidence_id: str, pattern: str = "", offset: int = 0) -> str:
    output = state.get("_evidence_outputs", {}).get(evidence_id)
    if output is None:
        return "Error: unknown evidence_id; use an ID from an older-result excerpt."
    start = max(0, offset)
    if pattern:
        found = output.casefold().find(pattern.casefold(), start)
        if found < 0:
            return "No literal match in this cached result; this does not establish absence outside it."
        start = max(0, found - 400)
    end = min(len(output), start + 6000)
    return json.dumps(
        {
            "evidence_id": evidence_id,
            "offset": start,
            "next_offset": end if end < len(output) else None,
            "total_characters": len(output),
            "content": output[start:end],
        },
        ensure_ascii=False,
    )
