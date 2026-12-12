"""Compact old tool payloads without deleting calls, evidence or recent results."""

from __future__ import annotations

import hashlib
import json
import math
import re

from agents.run_config import ModelInputData

_COMPACTION_THRESHOLD_CHARS = 48_000
_HISTORY_COMPACTION_THRESHOLD_CHARS = 24_000
_COMPACTED_OUTPUT_CHARS = 2_400
_MAX_INLINE_TOOL_RESULT_CHARS = 100_000
_EVIDENCE_BATCH_CHARS = 20_000
_RECENT_OUTPUT_COUNT = 4
_BATCH_MARKER = "[Large result batch; "
_OLDER_RESULT_MARKER = "[Older result; "
_TOKEN_PATTERN = re.compile(r"[a-z0-9]+(?:[._/-][a-z0-9]+)*")
_STOP_WORDS = {
    "about",
    "after",
    "also",
    "already",
    "before",
    "between",
    "check",
    "continue",
    "does",
    "each",
    "established",
    "from",
    "have",
    "into",
    "investigation",
    "make",
    "only",
    "original",
    "other",
    "prior",
    "should",
    "that",
    "their",
    "there",
    "these",
    "this",
    "those",
    "through",
    "using",
    "what",
    "when",
    "where",
    "which",
    "with",
}


def _tokens(value: str) -> set[str]:
    tokens = set()
    for token in _TOKEN_PATTERN.findall(value.casefold()):
        parts = re.split(r"[./_-]+", token)
        tokens.add(token)
        tokens.update(part for part in parts if len(part) >= 3)
    return {token for token in tokens if len(token) >= 3 and token not in _STOP_WORDS}


def _task_text(run, tool_input: str = "") -> str:
    state = run.request_state
    return " ".join(
        (
            str(state.get("query") or ""),
            str(getattr(run, "collaboration_task", "") or ""),
            json.dumps(state.get("_runtime_scope") or {}, ensure_ascii=False),
            tool_input,
        )
    )


def _extract_records(output: str) -> tuple[str, list]:  # noqa: C901
    """Extract JSON documents or useful text lines without splitting records."""
    decoder = json.JSONDecoder()
    documents = []
    context = []
    cursor = 0
    while cursor < len(output):
        next_object = output.find("{", cursor)
        next_array = output.find("[", cursor)
        starts = [index for index in (next_object, next_array) if index >= 0]
        if not starts:
            tail = output[cursor:].strip()
            if tail:
                context.append(tail)
            break
        start = min(starts)
        prefix = output[cursor:start].strip()
        if prefix:
            context.append(prefix)
        try:
            value, end = decoder.raw_decode(output, start)
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        documents.append(value)
        cursor = end

    records = []
    for document in documents:
        if isinstance(document, list):
            records.extend(document)
        elif isinstance(document, dict):
            collection_key = next(
                (
                    key
                    for key in ("items", "resources", "results", "pods", "deployments")
                    if isinstance(document.get(key), list)
                ),
                None,
            )
            if collection_key is None:
                records.append(document)
            else:
                records.extend(document[collection_key])
                metadata = {
                    key: value
                    for key, value in document.items()
                    if key != collection_key
                }
                if metadata:
                    context.append(json.dumps(metadata, ensure_ascii=False))
        else:
            records.append(document)

    if records:
        return "\n".join(context), records
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    return "", lines


def _record_batches(output: str, task_text: str) -> dict:  # noqa: C901
    try:
        context, records = _extract_records(output)
    except (RecursionError, ValueError):
        context, records = "", []
    if not records:
        records = [output]
    query_terms = _tokens(task_text)
    rendered = [
        json.dumps(record, ensure_ascii=False, default=str, separators=(",", ":"))
        if not isinstance(record, str)
        else record
        for record in records
    ]
    record_terms = [_tokens(text) for text in rendered]
    document_frequency = {
        term: sum(term in terms for terms in record_terms) for term in query_terms
    }
    ranked = []
    for index, (record, text, terms) in enumerate(
        zip(records, rendered, record_terms, strict=True)
    ):
        score = sum(
            math.log1p((len(records) + 1) / (document_frequency[term] + 1))
            for term in query_terms
            if term in terms
        )
        ranked.append((index, record, text, score))
    ranked.sort(key=lambda item: (-item[3], item[0]))

    batches = []
    current_records = []
    current_size = 0

    def flush():
        nonlocal current_records, current_size
        if current_records:
            batches.append({"records": current_records})
            current_records = []
            current_size = 0

    for index, record, text, _score in ranked:
        item = {"source_index": index, "record": record}
        item_size = len(text) + 64
        if item_size > _EVIDENCE_BATCH_CHARS:
            flush()
            fragments = [
                text[start : start + _EVIDENCE_BATCH_CHARS - 256]
                for start in range(0, len(text), _EVIDENCE_BATCH_CHARS - 256)
            ]
            for part, fragment in enumerate(fragments):
                batches.append(
                    {
                        "record_fragment": {
                            "source_index": index,
                            "part": part,
                            "parts": len(fragments),
                            "content": fragment,
                        }
                    }
                )
            continue
        if current_records and current_size + item_size > _EVIDENCE_BATCH_CHARS:
            flush()
        current_records.append(item)
        current_size += item_size
    flush()
    return {
        "context": context[:1_000],
        "context_truncated": len(context) > 1_000,
        "records_total": len(records),
        "batches": batches,
    }


def _render_batch(evidence_id: str, batch_data: dict, batch: int) -> str:
    batches = batch_data["batches"]
    if batch < 0 or batch >= len(batches):
        return json.dumps(
            {
                "error": "batch is outside the available range",
                "evidence_id": evidence_id,
                "total_batches": len(batches),
            }
        )
    return json.dumps(
        {
            "evidence_id": evidence_id,
            "batch": batch,
            "total_batches": len(batches),
            "records_total": batch_data["records_total"],
            "next_batch": batch + 1 if batch + 1 < len(batches) else None,
            "context": batch_data["context"] if batch == 0 else "",
            "context_truncated": batch_data["context_truncated"]
            if batch == 0
            else False,
            **batches[batch],
        },
        ensure_ascii=False,
    )


def _ranked_old_result_excerpt(  # noqa: C901 - selects complete records before bounded snippets
    evidence_id: str,
    batch_data: dict,
    task_text: str,
    max_chars: int = 2_000,
) -> str:
    """Keep relevant complete records inline while leaving the original result retrievable."""
    body = {
        "evidence_id": evidence_id,
        "note": "Relevant records are shown first; omitted records are not evidence of absence.",
        "records_total": batch_data.get("records_total", 0),
        "result_context": str(batch_data.get("context", ""))[:300],
        "context_truncated": bool(batch_data.get("context_truncated")),
        "excerpt": [],
    }
    batches = batch_data.get("batches") or []
    terms = sorted(_tokens(task_text), key=len, reverse=True)
    remaining = max_chars
    for batch in batches:
        if "records" in batch:
            for entry in batch["records"]:
                record = entry.get("record")
                candidate = {
                    "source_index": entry.get("source_index"),
                    "record": record,
                }
                encoded = json.dumps(candidate, ensure_ascii=False, default=str)
                if len(encoded) <= remaining:
                    body["excerpt"].append(candidate)
                    remaining -= len(encoded) + 1
                    continue
                if body["excerpt"]:
                    break
                text = json.dumps(record, ensure_ascii=False, default=str)
                folded = text.casefold()
                position = next(
                    (folded.find(term) for term in terms if folded.find(term) >= 0), 0
                )
                start = max(0, position - 300)
                snippet = text[start : start + max(200, remaining - 180)]
                body["excerpt"].append(
                    {
                        "source_index": entry.get("source_index"),
                        "record_excerpt": snippet,
                        "partial_record": True,
                    }
                )
                remaining = 0
                break
        elif "record_fragment" in batch:
            fragment = batch["record_fragment"]
            text = str(fragment.get("content", ""))
            folded = text.casefold()
            position = next(
                (folded.find(term) for term in terms if folded.find(term) >= 0), 0
            )
            start = max(0, position - 300)
            body["excerpt"].append(
                {
                    "source_index": fragment.get("source_index"),
                    "record_excerpt": text[start : start + max(200, remaining - 180)],
                    "partial_record": True,
                }
            )
            break
        if remaining <= 0:
            break
    excerpt = json.dumps(body, ensure_ascii=False, default=str)
    if len(excerpt) > max_chars:
        # The evidence reference remains usable even if a single record is too wide.
        first_record = body["excerpt"][:1]
        if first_record and "record" in first_record[0]:
            first_record = [
                {
                    "source_index": first_record[0].get("source_index"),
                    "record_excerpt": json.dumps(
                        first_record[0]["record"], ensure_ascii=False, default=str
                    )[:400],
                    "partial_record": True,
                }
            ]
        elif first_record and "record_excerpt" in first_record[0]:
            first_record = [
                {
                    **first_record[0],
                    "record_excerpt": str(first_record[0]["record_excerpt"])[:350],
                }
            ]
        excerpt = json.dumps(
            {
                "evidence_id": evidence_id,
                "note": "Retrieve the relevant complete record; omitted records are not evidence of absence.",
                "records_total": batch_data.get("records_total", 0),
                "first_relevant_record": first_record,
            },
            ensure_ascii=False,
            default=str,
        )
    return (
        f"{_OLDER_RESULT_MARKER}full evidence_id={evidence_id}. Use read_investigation_evidence "
        f"to retrieve exact content or more relevant records. This excerpt is relevance-ranked, "
        f"not a completeness check.]\n{excerpt}"
    )


def _large_result_batch(evidence_id: str, batch_data: dict) -> str:
    page = _render_batch(evidence_id, batch_data, 0)
    total = len(batch_data["batches"])
    return (
        f"{_BATCH_MARKER}showing the most relevant complete records first "
        f"(batch 1 of {total}; {batch_data['records_total']} records total). "
        f"This is not the full result. Use read_investigation_evidence with "
        f"batch=1 for the next group (batch indexes start at 0); inspect all batches before making an "
        f"absence or completeness claim.]\n{page}"
    )


def _evidence_page(evidence_id: str, output: str, offset: int = 0) -> str:
    start = max(0, min(offset, len(output)))
    end = min(len(output), start + _EVIDENCE_BATCH_CHARS)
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


def cache_large_tool_output(state: dict, evidence_id: str, output: str) -> str:
    """Keep an oversized tool result request-scoped and return its first page."""
    state.setdefault("_evidence_outputs", {})[evidence_id] = output
    return _evidence_page(evidence_id, output)


def _under_budget_pressure(state):
    budget = state.get("_investigation_max_input_tokens") or 0
    spent = state.get("_investigation_budget_reserved_input_tokens") or 0
    return budget > 0 and spent >= budget // 2


def _latest_turn_output_count(items: list) -> int:
    """Count trailing tool outputs from the latest turn so parallel calls stay readable."""
    count = 0
    for item in reversed(items):
        if isinstance(item, dict) and item.get("type") == "function_call_output":
            count += 1
        elif count > 0:
            break
    return count


def _compact_repeated_history(items, state):
    """Keep user turns and the latest answer inline; page older answers under budget pressure."""
    query = state.get("query") or ""
    _, marker, tail = query.partition("## Prior thread (reference only)\n")
    history, current, _ = tail.rpartition("\n\n## Current question\n")
    if not marker or not current or len(history) < _HISTORY_COMPACTION_THRESHOLD_CHARS:
        return False
    turns = re.split(
        r"\n(?=\[(?:user|assistant|assistant investigation notes|latest investigation findings))",
        history,
    )
    answers = [i for i, turn in enumerate(turns) if turn.startswith("[assistant")]
    latest_answer = answers[-1] if answers else None
    key = "thread-" + hashlib.sha256(history.encode()).hexdigest()[:24]
    for i, turn in enumerate(turns):
        if (
            (turn.startswith("[assistant") and i != latest_answer)
            or turn.startswith("[latest investigation findings")
        ) and len(turn) > 800:
            turns[i] = (
                turn[:500] + f"… [full prior thread: read_investigation_evidence {key}]"
            )
    short = "\n".join(turns)
    if len(short) >= len(history):
        return False
    changed = False
    for i, item in enumerate(items):
        if isinstance(item, dict) and item.get("role") == "user":
            content = item.get("content")
            if isinstance(content, str) and history in content:
                items[i] = {**item, "content": content.replace(history, short)}
                changed = True
    if changed and key not in state.get("_evidence_outputs", {}):
        state.setdefault("_evidence_outputs", {})[key] = history
        state.setdefault("trace", []).append(
            {
                "event": "thread_history_compacted",
                "evidence_id": key,
                "characters_saved": len(history) - len(short),
            }
        )
    return changed


def compact_model_input(data):  # noqa: C901 - integrates evidence, direction, and advisory guidance
    model_data = _compact_model_input(data)
    run = getattr(data.context, "context", data.context)
    state = getattr(run, "request_state", {})
    runtime_context = []
    if state.get("_core_peer_guidance"):
        from src.agents.agent_context import planned_task_id

        task_id = planned_task_id.get()
        guidance = state["_core_peer_guidance"].get(task_id)
        if (
            guidance
            and data.agent.name == guidance["agent"]
            and "progress_review" not in getattr(run, "active_agents", ())
        ):
            if not guidance.get("delivered"):
                guidance["delivered"] = True
                state.setdefault("trace", []).append(
                    {
                        "event": "core_direction_delivered",
                        "id": task_id,
                        "finding_id": guidance["finding_id"],
                        "next_check": guidance["next_check"],
                    }
                )
            directions = (
                f"{guidance['finding']}\nCORE requests: {guidance['next_check']}"
            )
            runtime_context.append(
                "Current direction from CORE. It supersedes conflicting earlier checks. "
                "Reuse existing evidence and stop work on superseded checks:\n"
                + directions
            )
    recommender = state.get("_tool_recommender")
    if recommender is None or run is None:
        return _append_runtime_context(model_data, runtime_context)
    try:
        recommendation = recommender.recommend(run, data.agent)
    except Exception:
        import logging

        logging.getLogger(__name__).exception(
            "[tool_recommender] could not prepare a recommendation"
        )
        return _append_runtime_context(model_data, runtime_context)
    if not recommendation:
        return _append_runtime_context(model_data, runtime_context)
    state.setdefault("trace", []).append(
        {
            "event": "tool_recommendation",
            "tool": recommendation["tool"],
            "probability": recommendation["probability"],
            "observations": recommendation["observations"],
        }
    )
    inputs = ", ".join(recommendation["required_inputs"]) or "none required"
    matches = (
        ", ".join(recommendation["matched_terms"])
        or "learned outcomes and current state"
    )
    tool_guidance = state.get("_tool_guidance")
    procedural_guidance = ""
    if tool_guidance is not None:
        try:
            cache = state.setdefault("_tool_guidance_cache", {})
            key = (recommendation["provider"], recommendation["tool"])
            if key not in cache:
                cache[key] = tool_guidance.guidance_for(*key)
            procedural_guidance = cache[key]
        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "[tool_guidance] could not load recommendation guidance"
            )
    tool_context = (
        "\nNext likely tool (online model recommendation; evaluate before using): "
        f"{recommendation['tool']} via {recommendation['provider']} "
        f"(estimated probability {recommendation['probability']:.2f}; "
        f"observed outcomes {recommendation['observations']}). "
        f"Why: {matches}. Required inputs from its live schema: {inputs}. "
        "The recommendation is advisory. Use it if it fits the task and evidence gap; "
        "otherwise choose a better action. Do not invent missing input values. "
        "The full permitted catalogue remains available through discover_tools."
        + (
            " Apply these evolving, cross-team observations for this tool; they "
            "are tentative and must be checked against the live schema and response:\n"
            + procedural_guidance
            if procedural_guidance
            else ""
        )
    )
    runtime_context.append(tool_context)
    return _append_runtime_context(model_data, runtime_context)


def _append_runtime_context(model_data: ModelInputData, sections: list[str]):
    """Keep request-specific hints out of the stable, cacheable agent prompt."""
    sections = [section.strip() for section in sections if section and section.strip()]
    if not sections:
        return model_data
    message = (
        "Request-specific operating context. Apply it to this turn while following "
        "the stable agent instructions above:\n\n" + "\n\n".join(sections)
    )
    return ModelInputData(
        input=[*model_data.input, {"role": "system", "content": message}],
        instructions=model_data.instructions,
    )


def _compact_model_input(data):  # noqa: C901
    run = data.context
    if hasattr(run, "context"):
        run = run.context
    if run is None or not hasattr(run, "request_state"):
        return data.model_data
    items = data.model_data.input
    outputs = [
        (index, item)
        for index, item in enumerate(items)
        if isinstance(item, dict)
        and item.get("type") == "function_call_output"
        and isinstance(item.get("output"), str)
    ]
    # Only agents with the cache reader can receive compacted result references.
    if not any(
        getattr(tool, "name", "") == "read_investigation_evidence"
        for tool in data.agent.tools
    ):
        return data.model_data
    compacted = list(items)
    saved = 0
    pressure = _under_budget_pressure(run.request_state)
    changed = pressure and _compact_repeated_history(compacted, run.request_state)
    cache = run.request_state.setdefault("_evidence_outputs", {})
    evidence_batches = run.request_state.setdefault("_evidence_batches", {})
    batched_calls = run.request_state.setdefault("_evidence_batched_calls", set())
    call_inputs = {
        item.get("call_id"): str(item.get("arguments") or "")
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "function_call"
        and item.get("call_id")
    }

    # Page large outputs immediately, including the newest result, so a large
    # tool response is never passed to the model as one oversized input.
    inline_limit = (
        _COMPACTION_THRESHOLD_CHARS if pressure else _MAX_INLINE_TOOL_RESULT_CHARS
    )
    for index, item in outputs:
        output = item["output"]
        if output.startswith(_BATCH_MARKER):
            continue
        key = item.get("call_id")
        if not key:
            continue
        if len(output) <= inline_limit:
            continue
        cached = cache.get(key)
        if cached is None:
            cache[key] = output
            cached = output
        batch_data = evidence_batches.get(key)
        if batch_data is None:
            batch_data = _record_batches(
                cached, _task_text(run, call_inputs.get(key, ""))
            )
            evidence_batches[key] = batch_data
        replacement = _large_result_batch(key, batch_data)
        compacted[index] = {**item, "output": replacement}
        changed = True
        if key not in batched_calls:
            batched_calls.add(key)
            run.request_state.setdefault("trace", []).append(
                {
                    "event": "evidence_batched",
                    "evidence_id": key,
                    "total_characters": len(cached),
                    "batch_count": len(batch_data["batches"]),
                    "record_count": batch_data["records_total"],
                }
            )

    if (
        not pressure
        and sum(len(item["output"]) for _, item in outputs)
        <= _COMPACTION_THRESHOLD_CHARS
    ):
        return (
            ModelInputData(input=compacted, instructions=data.model_data.instructions)
            if changed
            else data.model_data
        )

    recent_count = max(
        1 if pressure else _RECENT_OUTPUT_COUNT,
        _latest_turn_output_count(items),
    )
    for index, item in outputs[:-recent_count]:
        output = compacted[index]["output"]
        if (
            len(output) <= _COMPACTED_OUTPUT_CHARS
            or output.startswith(_BATCH_MARKER)
            or output.startswith(_OLDER_RESULT_MARKER)
        ):
            continue
        key = item.get("call_id")
        if not key:
            continue
        original = cache.setdefault(key, output)
        batch_data = evidence_batches.get(key)
        if batch_data is None:
            batch_data = _record_batches(
                original, _task_text(run, call_inputs.get(key, ""))
            )
            evidence_batches[key] = batch_data
        excerpt = _ranked_old_result_excerpt(
            key,
            batch_data,
            _task_text(run, call_inputs.get(key, "")),
        )
        compacted[index] = {**item, "output": excerpt}
        saved += len(original) - len(excerpt)
        changed = True
    if saved:
        run.request_state.setdefault("trace", []).append(
            {"event": "evidence_compacted", "characters_saved": saved}
        )
    if not changed:
        return data.model_data
    return ModelInputData(input=compacted, instructions=data.model_data.instructions)


def evidence_slice(
    state: dict,
    evidence_id: str,
    pattern: str = "",
    offset: int = 0,
    batch: int | None = None,
) -> str:
    output = state.get("_evidence_outputs", {}).get(evidence_id)
    if output is None:
        return "Error: unknown evidence_id; use an ID from an older-result excerpt."
    if batch is not None:
        batch_data = state.get("_evidence_batches", {}).get(evidence_id)
        if batch_data is None:
            return _evidence_page(
                evidence_id, output, max(0, batch) * _EVIDENCE_BATCH_CHARS
            )
        return _render_batch(evidence_id, batch_data, batch)
    start = max(0, offset)
    if pattern:
        found = output.casefold().find(pattern.casefold(), start)
        if found < 0:
            return "No literal match in this cached result; this does not establish absence outside it."
        start = max(0, found - 400)
    return _evidence_page(evidence_id, output, start)


def clear_request_evidence_cache(state: dict) -> None:
    """Release request-local source payload caches when their owning run ends."""
    for key in (
        "_evidence_outputs",
        "_evidence_source_records",
        "_evidence_batches",
        "_evidence_batched_calls",
        "_read_tool_cache",
        "_fetch_urls_page_cache",
        "_mcp_content_outputs",
        "_playground_attachments",
    ):
        cached = state.pop(key, None)
        if hasattr(cached, "clear"):
            cached.clear()
