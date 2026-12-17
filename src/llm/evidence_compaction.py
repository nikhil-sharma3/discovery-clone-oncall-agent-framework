"""Compact old tool payloads without deleting calls, evidence or recent results."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from typing import Any

from agents.run_config import ModelInputData

_COMPACTION_THRESHOLD_CHARS = 24_000
_HISTORY_COMPACTION_THRESHOLD_CHARS = 16_000
_COMPACTED_OUTPUT_CHARS = 2_400
_MAX_INLINE_TOOL_RESULT_CHARS = 24_000
_UNCOMPACTED_HIGH_WATER_CHARS = 120_000
_UNCOMPACTED_PRESSURE_HIGH_WATER_CHARS = 60_000
_MIN_COMPACTION_SAVINGS_CHARS = 12_000
_MIN_PRESSURE_COMPACTION_SAVINGS_CHARS = 6_000
_EVIDENCE_BATCH_CHARS = 12_000
_MAX_EVIDENCE_ENTRY_CHARS = 2_000_000
_MAX_PERSISTED_EVIDENCE_ENTRIES = 128
_MAX_PERSISTED_EVIDENCE_TOTAL_CHARS = 8_000_000
_MAX_PERSISTED_EVIDENCE_TOMBSTONES = 256
_RECENT_OUTPUT_COUNT = 4
_BOOKKEEPING_TOOLS = frozenset(
    {
        "discover_tools",
        "read_shared_findings",
        "update_shared_findings",
        "update_investigation",
    }
)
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


_CANONICAL_TOP_COLLECTION_KEYS = (
    "items",
    "resources",
    "results",
    "pods",
    "deployments",
)
_ENVELOPE_COLLECTION_KEYS = frozenset(
    {
        *_CANONICAL_TOP_COLLECTION_KEYS,
        "records",
        "entries",
        "content",
        "nodes",
        "edges",
        "hits",
        "rows",
        "documents",
        "events",
        "logs",
        "matches",
        "objects",
        "files",
        "commits",
        "issues",
        "executions",
        "runs",
        "data",
    }
)
_ENVELOPE_SKIP_LIST_KEYS = frozenset({"warnings", "errors", "messages", "notices"})


def _unwrap_record_list(items: list) -> list:
    """Unwrap single-element nested arrays (e.g. `[[...]]` projections) without losing flat lists."""
    current = items
    while len(current) == 1 and isinstance(current[0], list):
        current = current[0]
    return current


def _compact_first_metadata(meta: dict[str, Any]) -> dict[str, Any]:
    """Order compact scalar/cursor fields ahead of multi-hundred-char strings so context[:1000] retains cursors."""
    scored: list[tuple[int, int, str, Any]] = []
    for index, (key, value) in enumerate(meta.items()):
        encoded_len = len(json.dumps(value, ensure_ascii=False, default=str))
        bucket = 0 if encoded_len <= 256 else 1
        scored.append((bucket, index, key, value))
    scored.sort(key=lambda item: (item[0], item[1]))
    return {key: value for _bucket, _idx, key, value in scored}


def _is_nonempty_collection_candidate(
    key: str, candidate: list, doc_chars: int
) -> bool:
    unwrapped = _unwrap_record_list(candidate)
    if not unwrapped:
        return False
    lowered = str(key).casefold()
    if lowered in _ENVELOPE_SKIP_LIST_KEYS:
        return False
    if lowered in _ENVELOPE_COLLECTION_KEYS:
        return True
    if len(unwrapped) < 2 or doc_chars < 4_000:
        return False
    list_chars = len(json.dumps(unwrapped, ensure_ascii=False, default=str))
    return list_chars >= 4_000 and list_chars >= int(doc_chars * 0.6)


def _dedup_records(items: list) -> list:
    seen: set[bytes] = set()
    unique: list = []
    for item in items:
        if isinstance(item, (dict, list)):
            raw = json.dumps(
                item, sort_keys=True, ensure_ascii=False, default=str
            ).encode("utf-8")
            digest = hashlib.blake2b(raw, digest_size=12).digest()
            if digest in seen:
                continue
            seen.add(digest)
        unique.append(item)
    return unique


def _metadata_within_envelope_bounds(extracted: list, metadata: dict[str, Any]) -> bool:
    """Ensure remaining metadata does not dwarf the extracted list (preventing context[:1000] data loss)."""
    if not metadata:
        return True
    meta_chars = len(json.dumps(metadata, ensure_ascii=False, default=str))
    if meta_chars <= 4_000:
        return True
    list_chars = len(json.dumps(extracted, ensure_ascii=False, default=str))
    return meta_chars <= list_chars


def _extract_dict_records(
    document: dict[str, Any],
) -> tuple[list, dict[str, Any] | None]:  # noqa: C901
    """Generically extract record arrays from top-level or 1-level nested JSON envelopes."""
    doc_chars = len(json.dumps(document, ensure_ascii=False, default=str))

    top_collections = [
        key
        for key, value in document.items()
        if isinstance(value, list)
        and _is_nonempty_collection_candidate(key, value, doc_chars)
    ]
    if top_collections:
        extracted: list = []
        for key in top_collections:
            extracted.extend(_unwrap_record_list(document[key]))
        if len(top_collections) > 1:
            extracted = _dedup_records(extracted)
        raw_meta = {k: v for k, v in document.items() if k not in top_collections}
        if _metadata_within_envelope_bounds(extracted, raw_meta):
            ordered = _compact_first_metadata(raw_meta)
            return extracted, (ordered or None)

    # Scan 1-level nested sub-objects (e.g. REST/GraphQL `{"data": {"content": [...]}, "pagination": {...}}`).
    nested_extracted: list = []
    matched_parents: dict[str, set[str]] = {}
    for parent_key, parent_val in document.items():
        if not isinstance(parent_val, dict):
            continue
        parent_chars = len(json.dumps(parent_val, ensure_ascii=False, default=str))
        for child_key, child_val in parent_val.items():
            if isinstance(child_val, list) and _is_nonempty_collection_candidate(
                child_key, child_val, max(doc_chars, parent_chars)
            ):
                matched_parents.setdefault(parent_key, set()).add(child_key)
                nested_extracted.extend(_unwrap_record_list(child_val))
    if matched_parents:
        if sum(len(v) for v in matched_parents.values()) > 1:
            nested_extracted = _dedup_records(nested_extracted)
        meta_copy: dict[str, Any] = {}
        for key, value in document.items():
            if key in matched_parents and isinstance(value, dict):
                rem = {k: v for k, v in value.items() if k not in matched_parents[key]}
                if rem:
                    meta_copy[key] = rem
            else:
                meta_copy[key] = value
        if _metadata_within_envelope_bounds(nested_extracted, meta_copy):
            ordered = _compact_first_metadata(meta_copy)
            return nested_extracted, (ordered or None)

    # Check stringified JSON array or NDJSON fields inside tool wrappers (e.g. `{"output": "[...]" | "{...}\n{...}"}`).
    for key, value in document.items():
        if not isinstance(value, str) or len(value) < 512:
            continue
        stripped_val = value.lstrip()
        if stripped_val.startswith("["):
            try:
                parsed = json.loads(stripped_val)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, list) and len(_unwrap_record_list(parsed)) >= 2:
                unwrapped = _unwrap_record_list(parsed)
                raw_meta = {k: v for k, v in document.items() if k != key}
                if _metadata_within_envelope_bounds(unwrapped, raw_meta):
                    ordered = _compact_first_metadata(raw_meta)
                    return unwrapped, (ordered or None)
        elif stripped_val.startswith("{") and "\n" in stripped_val:
            ndjson_records = []
            for raw_line in stripped_val.splitlines():
                line = raw_line.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(obj, dict):
                    ndjson_records.append(obj)
            if len(ndjson_records) >= 2:
                raw_meta = {k: v for k, v in document.items() if k != key}
                if _metadata_within_envelope_bounds(ndjson_records, raw_meta):
                    ordered = _compact_first_metadata(raw_meta)
                    return ndjson_records, (ordered or None)

    # Preserve original empty-list fallback for canonical top-level collection keys when no records exist.
    empty_canonical = next(
        (key for key in _CANONICAL_TOP_COLLECTION_KEYS if document.get(key) == []),
        None,
    )
    if empty_canonical is not None:
        raw_meta = {k: v for k, v in document.items() if k != empty_canonical}
        if _metadata_within_envelope_bounds([], raw_meta):
            ordered = _compact_first_metadata(raw_meta)
            return [], (ordered or None)

    return [document], None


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
            records.extend(_unwrap_record_list(document))
        elif isinstance(document, dict):
            extracted, metadata = _extract_dict_records(document)
            records.extend(extracted)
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
        f"{_OLDER_RESULT_MARKER}full evidence_id={evidence_id}. Use process_investigation_evidence "
        f"or run_local_python (get_evidence_json('{evidence_id}')) for structured JSON, or "
        f"read_investigation_evidence for text excerpts. This excerpt is relevance-ranked, "
        f"not a completeness check.]\n{excerpt}"
    )


def _large_result_batch(evidence_id: str, batch_data: dict) -> str:
    page = _render_batch(evidence_id, batch_data, 0)
    total = len(batch_data["batches"])
    return (
        f"{_BATCH_MARKER}showing the most relevant complete records first "
        f"(batch 1 of {total}; {batch_data['records_total']} records total). "
        f"This is not the full result. For structured JSON, prefer filtering or aggregating "
        f"in one pass with process_investigation_evidence or run_local_python "
        f"(get_evidence_json('{evidence_id}')) instead of paging raw batches; for unstructured text, "
        f"use read_investigation_evidence with batch=1 for the next group (batch indexes start at 0). "
        f"Inspect all relevant records before making an absence or completeness claim.]\n{page}"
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


def _normalize_derived_from(
    evidence_id: str,
    derived_from: list[str] | tuple[str, ...] | set[str] | None,
) -> list[str]:
    if not derived_from:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in derived_from:
        if not isinstance(raw, str):
            continue
        item = raw.strip()
        if not item or item == evidence_id or item in seen:
            continue
        seen.add(item)
        cleaned.append(item)
    return cleaned


def _record_tombstone(
    state: dict[str, Any],
    evidence_id: str,
    *,
    reason: str,
    invalidated_by: str | None = None,
) -> None:
    tombstones = state.setdefault("_evidence_tombstones", {})
    entry: dict[str, Any] = {
        "reason": str(reason or "invalidated")[:32],
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if invalidated_by:
        entry["invalidated_by"] = str(invalidated_by)[:120]
    tombstones.pop(evidence_id, None)
    tombstones[evidence_id] = entry
    while len(tombstones) > _MAX_PERSISTED_EVIDENCE_TOMBSTONES:
        tombstones.pop(next(iter(tombstones)))


def evidence_tombstone(
    state: dict[str, Any] | None, evidence_id: str
) -> dict[str, Any] | None:
    if not isinstance(state, dict) or not evidence_id:
        return None
    tombstones = state.get("_evidence_tombstones")
    if not isinstance(tombstones, dict):
        return None
    entry = tombstones.get(evidence_id)
    return dict(entry) if isinstance(entry, dict) else None


def evidence_miss_message(state: dict[str, Any] | None, evidence_id: str) -> str:
    """Return a deterministic, fail-fast miss message distinguishing evicted, invalidated, and absent keys."""
    tombstone = evidence_tombstone(state, evidence_id)
    if tombstone is not None:
        reason = tombstone.get("reason")
        if reason == "evicted":
            return (
                f"Error: evidence_id '{evidence_id}' was evicted from the evidence store "
                "due to capacity limits. Do not retry reading it with another evidence "
                "tool; re-query the source if still needed."
            )
        invalidated_by = tombstone.get("invalidated_by")
        detail = (
            f" (upstream changed/invalidated: {invalidated_by})"
            if invalidated_by
            else ""
        )
        return (
            f"Error: evidence_id '{evidence_id}' was invalidated{detail}. "
            "Do not retry reading it with another evidence tool; recompute or re-query "
            "from current evidence."
        )
    return (
        f"Error: evidence_id '{evidence_id}' is not in the current evidence store. "
        "Do not retry with other evidence tools; check list_evidence_ids() or run a fresh query."
    )


def _invalidate_dependents(
    state: dict[str, Any],
    root_ids: list[str],
    *,
    reason: str = "invalidated",
) -> list[str]:
    """Transitively invalidate any live artifacts whose derived_from references root_ids."""
    outputs = state.get("_evidence_outputs")
    meta_map = state.get("_evidence_meta")
    if not isinstance(outputs, dict) or not isinstance(meta_map, dict):
        return []
    batches = state.get("_evidence_batches")
    batched_calls = state.get("_evidence_batched_calls")
    queue = list(root_ids)
    visited = set(root_ids)
    invalidated: list[str] = []
    while queue:
        upstream = queue.pop(0)
        dependents = [
            eid
            for eid in list(outputs.keys())
            if eid not in visited
            and isinstance(meta_map.get(eid), dict)
            and upstream in (meta_map[eid].get("derived_from") or ())
        ]
        for dep_id in dependents:
            visited.add(dep_id)
            outputs.pop(dep_id, None)
            meta_map.pop(dep_id, None)
            if isinstance(batches, dict):
                batches.pop(dep_id, None)
            if isinstance(batched_calls, set):
                batched_calls.discard(dep_id)
            _record_tombstone(
                state,
                dep_id,
                reason=reason,
                invalidated_by=upstream,
            )
            invalidated.append(dep_id)
            queue.append(dep_id)
    return invalidated


def invalidate_evidence(
    state: dict[str, Any] | None,
    evidence_id: str,
    *,
    reason: str = "invalidated",
    invalidated_by: str | None = None,
) -> list[str]:
    """Deterministically remove an evidence entry, record its tombstone, and cascade to derived artifacts."""
    if state is None or not evidence_id:
        return []
    outputs = state.setdefault("_evidence_outputs", {})
    meta_map = state.setdefault("_evidence_meta", {})
    outputs.pop(evidence_id, None)
    meta_map.pop(evidence_id, None)
    batches = state.get("_evidence_batches")
    if isinstance(batches, dict):
        batches.pop(evidence_id, None)
    batched_calls = state.get("_evidence_batched_calls")
    if isinstance(batched_calls, set):
        batched_calls.discard(evidence_id)
    _record_tombstone(
        state,
        evidence_id,
        reason=reason,
        invalidated_by=invalidated_by,
    )
    cascaded = _invalidate_dependents(state, [evidence_id], reason="invalidated")
    return [evidence_id, *cascaded]


def reconcile_evidence_store(state: dict[str, Any] | None) -> list[str]:
    """Cascade invalidation for any live derived artifacts whose upstream is invalidated (eviction does not invalidate derived results)."""
    if not isinstance(state, dict):
        return []
    tombstones = state.get("_evidence_tombstones")
    if not isinstance(tombstones, dict) or not tombstones:
        return []
    invalidated_roots = [
        eid
        for eid, info in tombstones.items()
        if isinstance(info, dict) and info.get("reason") == "invalidated"
    ]
    if not invalidated_roots:
        return []
    return _invalidate_dependents(state, invalidated_roots, reason="invalidated")


def store_evidence(
    state: dict[str, Any] | None,
    evidence_id: str,
    payload: Any,
    *,
    source_tool: str = "",
    summary: str = "",
    content_type: str = "json",
    derived_from: list[str] | tuple[str, ...] | set[str] | None = None,
    overwrite_invalidates_dependents: bool = True,
) -> str | None:
    """Store a complete tokenized artifact in the conversation KV evidence store."""
    if state is None or not evidence_id:
        return None
    if isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(
            payload, ensure_ascii=False, default=str, separators=(",", ":")
        )
    if len(text) > _MAX_EVIDENCE_ENTRY_CHARS:
        return None
    outputs = state.setdefault("_evidence_outputs", {})
    previous = outputs.get(evidence_id)
    outputs[evidence_id] = text
    tombstones = state.get("_evidence_tombstones")
    if isinstance(tombstones, dict):
        tombstones.pop(evidence_id, None)
    meta = state.setdefault("_evidence_meta", {})
    cleaned_lineage = _normalize_derived_from(evidence_id, derived_from)
    entry_meta: dict[str, Any] = {
        "source_tool": str(source_tool or "")[:80],
        "summary": re.sub(r"\s+", " ", str(summary or "")).strip()[:240],
        "size_chars": len(text),
        "content_type": str(content_type or "text")[:32],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if cleaned_lineage:
        entry_meta["derived_from"] = cleaned_lineage
    meta[evidence_id] = entry_meta
    if overwrite_invalidates_dependents and previous is not None and previous != text:
        _invalidate_dependents(state, [evidence_id], reason="invalidated")
    return evidence_id


def export_evidence_store(
    state: dict[str, Any],
    *,
    max_entries: int = _MAX_PERSISTED_EVIDENCE_ENTRIES,
    max_total_chars: int = _MAX_PERSISTED_EVIDENCE_TOTAL_CHARS,
) -> dict[str, Any] | None:
    """Export bounded tokenized KV evidence entries and tombstones for conversation persistence."""
    reconcile_evidence_store(state)
    outputs = state.get("_evidence_outputs")
    tombstones_map = state.get("_evidence_tombstones")
    tombstones: dict[str, dict[str, Any]] = (
        {
            k: dict(v)
            for k, v in tombstones_map.items()
            if isinstance(k, str) and isinstance(v, dict)
        }
        if isinstance(tombstones_map, dict)
        else {}
    )
    if not isinstance(outputs, dict) or not outputs:
        if tombstones:
            return {"version": 2, "entries": {}, "tombstones": tombstones}
        return None
    meta_map = state.get("_evidence_meta")
    if not isinstance(meta_map, dict):
        meta_map = {}

    # Preserve newest entries first if total size exceeds the persistence budget.
    ordered_items = list(outputs.items())
    selected: list[tuple[str, dict[str, Any]]] = []
    evicted_ids: list[str] = []
    total_chars = 0
    for evidence_id, raw in reversed(ordered_items):
        if not isinstance(evidence_id, str) or not isinstance(raw, str):
            continue
        if evidence_id.startswith("thread-"):
            continue
        if not raw or len(raw) > _MAX_EVIDENCE_ENTRY_CHARS:
            continue
        if len(selected) >= max_entries or total_chars + len(raw) > max_total_chars:
            evicted_ids.append(evidence_id)
            continue
        raw_meta = meta_map.get(evidence_id)
        entry_meta = (
            dict(raw_meta)
            if isinstance(raw_meta, dict)
            else {
                "source_tool": "",
                "summary": "",
                "size_chars": len(raw),
                "content_type": "json"
                if raw.lstrip().startswith(("{", "["))
                else "text",
                "created_at": "",
            }
        )
        entry_meta["size_chars"] = len(raw)
        selected.append((evidence_id, {"payload": raw, "meta": entry_meta}))
        total_chars += len(raw)

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for evicted_id in reversed(evicted_ids):
        tombstones.pop(evicted_id, None)
        tombstones[evicted_id] = {"reason": "evicted", "at": now_iso}
    while len(tombstones) > _MAX_PERSISTED_EVIDENCE_TOMBSTONES:
        tombstones.pop(next(iter(tombstones)))

    if not selected and not tombstones:
        return None
    selected.reverse()
    result: dict[str, Any] = {"version": 2, "entries": dict(selected)}
    if tombstones:
        result["tombstones"] = tombstones
    return result


def hydrate_evidence_store(
    state: dict[str, Any], snapshot: dict[str, Any] | None
) -> int:
    """Hydrate conversation KV evidence and tombstones into request_state without clobbering newer entries."""
    if not isinstance(snapshot, dict):
        return 0
    tombstones = state.setdefault("_evidence_tombstones", {})
    raw_tombstones = snapshot.get("tombstones")
    if isinstance(raw_tombstones, dict):
        for evidence_id, info in raw_tombstones.items():
            if (
                isinstance(evidence_id, str)
                and isinstance(info, dict)
                and evidence_id not in tombstones
            ):
                tombstones[evidence_id] = dict(info)
    entries = snapshot.get("entries")
    if not isinstance(entries, dict):
        reconcile_evidence_store(state)
        return 0
    outputs = state.setdefault("_evidence_outputs", {})
    meta_map = state.setdefault("_evidence_meta", {})
    hydrated = 0
    for evidence_id, item in entries.items():
        if not isinstance(evidence_id, str) or not isinstance(item, dict):
            continue
        payload = item.get("payload")
        if not isinstance(payload, str):
            continue
        if evidence_id not in outputs:
            outputs[evidence_id] = payload
            tombstones.pop(evidence_id, None)
            hydrated += 1
        meta = item.get("meta")
        if isinstance(meta, dict) and evidence_id not in meta_map:
            meta_map[evidence_id] = {
                **meta,
                "size_chars": len(payload),
                "carried_forward": True,
            }
    reconcile_evidence_store(state)
    return hydrated


def format_evidence_manifest(state: dict[str, Any], *, max_entries: int = 32) -> str:
    """Render a compact table of contents for cached KV evidence (no raw payloads)."""
    outputs = state.get("_evidence_outputs")
    if not isinstance(outputs, dict) or not outputs:
        return ""
    meta_map = state.get("_evidence_meta")
    if not isinstance(meta_map, dict):
        meta_map = {}
    items = list(outputs.items())[-max_entries:]
    lines = [
        "Available cached evidence artifacts (tokenized originals with `{{secret:...}}` refs; "
        "pull on demand via `read_investigation_evidence`, `process_investigation_evidence`, or "
        "`run_local_python` `get_evidence(id)` / `get_evidence_json(id)` instead of re-fetching):"
    ]
    for evidence_id, raw in items:
        if not isinstance(raw, str):
            continue
        meta = (
            meta_map.get(evidence_id)
            if isinstance(meta_map.get(evidence_id), dict)
            else {}
        )
        source_tool = meta.get("source_tool") or "tool"
        size_chars = meta.get("size_chars") or len(raw)
        ctype = meta.get("content_type") or (
            "json" if raw.lstrip().startswith(("{", "[")) else "text"
        )
        summary = meta.get("summary") or ""
        hist = " [prior turn]" if meta.get("carried_forward") else ""
        desc = f": {summary}" if summary else ""
        lines.append(
            f"- `{evidence_id}` ({source_tool}, {size_chars:,} chars, {ctype}){hist}{desc}"
        )
    if len(outputs) > max_entries:
        lines.append(
            f"- ... ({len(outputs) - max_entries} earlier artifact(s); "
            "call list_evidence_ids() in run_local_python to inspect all)"
        )
    return "\n".join(lines)


def cache_large_tool_output(
    state: dict,
    evidence_id: str,
    output: str,
    *,
    source_tool: str = "",
    summary: str = "",
) -> str:
    """Keep an oversized tool result in the KV evidence store and return its first page."""
    ctype = "json" if output.lstrip().startswith(("{", "[")) else "text"
    store_evidence(
        state,
        evidence_id,
        output,
        source_tool=source_tool,
        summary=summary,
        content_type=ctype,
    )
    return _evidence_page(evidence_id, output)


def _under_budget_pressure(state):
    budget = state.get("_investigation_max_input_tokens") or 0
    spent = state.get("_investigation_budget_reserved_input_tokens") or 0
    return budget > 0 and spent >= int(budget * 0.75)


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
    recommended_tool = recommendation["tool"]
    if recommended_tool in _BOOKKEEPING_TOOLS:
        prior_tools = {
            call.get("tool")
            for call in getattr(run, "tool_calls_log", []) or []
            if isinstance(call, dict)
        }
        if recommended_tool in prior_tools:
            return _append_runtime_context(model_data, runtime_context)
    state.setdefault("trace", []).append(
        {
            "event": "tool_recommendation",
            "tool": recommended_tool,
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
    extra_guidance_sections: list[str] = []
    if tool_guidance is not None:
        try:
            cache = state.setdefault("_tool_guidance_cache", {})
            delivered = state.setdefault("_tool_guidance_delivered", set())
            key = (recommendation["provider"], recommended_tool)
            if key not in cache:
                loaded = tool_guidance.guidance_for(*key)
                cache[key] = loaded if isinstance(loaded, str) else ""
            if key not in delivered and cache[key]:
                procedural_guidance = cache[key]
                delivered.add(key)

            # Also surface guidance once for non-local tools actually invoked in recent turns
            # when the agent overrode the ranker's prediction (no extra calls on Turn 0).
            from src.agents.tool_selection import mcp_provider_for_tool

            for call in reversed((getattr(run, "tool_calls_log", []) or [])[-4:]):
                if len(extra_guidance_sections) >= 2 or not isinstance(call, dict):
                    break
                used_name = str(call.get("tool") or "")
                if (
                    not used_name
                    or used_name == recommended_tool
                    or used_name in _BOOKKEEPING_TOOLS
                    or used_name.startswith("delegate_to_")
                    or call.get("internal")
                ):
                    continue
                used_provider = mcp_provider_for_tool(used_name) or "local"
                if used_provider == "local":
                    continue
                used_key = (used_provider, used_name)
                if used_key in delivered:
                    continue
                if used_key not in cache:
                    loaded_extra = tool_guidance.guidance_for(*used_key)
                    cache[used_key] = (
                        loaded_extra if isinstance(loaded_extra, str) else ""
                    )
                if cache[used_key]:
                    extra_guidance_sections.append(
                        f"Operational guidance for `{used_name}` ({used_provider}):\n{cache[used_key]}"
                    )
                    delivered.add(used_key)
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
    runtime_context.extend(extra_guidance_sections)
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
    newly_saved = 0
    pressure = _under_budget_pressure(run.request_state)
    changed = pressure and _compact_repeated_history(compacted, run.request_state)
    cache = run.request_state.setdefault("_evidence_outputs", {})
    evidence_batches = run.request_state.setdefault("_evidence_batches", {})
    batched_calls = run.request_state.setdefault("_evidence_batched_calls", set())
    compacted_excerpts: dict[str, str] = run.request_state.setdefault(
        "_evidence_compacted_excerpts", {}
    )
    call_inputs = {
        item.get("call_id"): str(item.get("arguments") or "")
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "function_call"
        and item.get("call_id")
    }
    call_names = {
        item.get("call_id"): str(item.get("name") or "")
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
            store_evidence(
                run.request_state,
                key,
                output,
                source_tool=call_names.get(key, ""),
                summary="Compacted large tool output",
                content_type="json"
                if output.lstrip().startswith(("{", "["))
                else "text",
            )
            cached = cache.setdefault(key, output)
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

    # Re-apply previously locked compacted excerpts deterministically so the
    # prompt prefix remains byte-identical across turns and preserves LLM
    # prefix caching. Only advance the compaction watermark in infrequent
    # step-function waves when uncompacted inline outputs exceed the high-water
    # mark (instead of mutating one older message on every single turn).
    for index, item in outputs:
        key = item.get("call_id")
        if key and key in compacted_excerpts:
            if compacted[index]["output"] != compacted_excerpts[key]:
                compacted[index] = {**item, "output": compacted_excerpts[key]}
                changed = True

    uncompacted_inline_chars = sum(
        len(compacted[idx]["output"])
        for idx, item in outputs
        if (item.get("call_id") or "") not in compacted_excerpts
        and not compacted[idx]["output"].startswith(_BATCH_MARKER)
        and not compacted[idx]["output"].startswith(_OLDER_RESULT_MARKER)
    )
    high_water = (
        _UNCOMPACTED_PRESSURE_HIGH_WATER_CHARS
        if pressure
        else _UNCOMPACTED_HIGH_WATER_CHARS
    )
    if uncompacted_inline_chars <= high_water:
        return (
            ModelInputData(input=compacted, instructions=data.model_data.instructions)
            if changed
            else data.model_data
        )

    recent_count = max(
        1 if pressure else _RECENT_OUTPUT_COUNT,
        _latest_turn_output_count(items),
    )
    pending_compactions: list[tuple[int, dict, str, str, int]] = []
    candidate_saved = 0
    for index, item in outputs[:-recent_count]:
        key = item.get("call_id")
        if not key or key in compacted_excerpts:
            continue
        output = compacted[index]["output"]
        if (
            len(output) <= _COMPACTED_OUTPUT_CHARS
            or output.startswith(_BATCH_MARKER)
            or output.startswith(_OLDER_RESULT_MARKER)
        ):
            continue
        if key not in cache:
            store_evidence(
                run.request_state,
                key,
                output,
                source_tool=call_names.get(key, ""),
                summary="Compacted prior tool output",
                content_type="json"
                if output.lstrip().startswith(("{", "["))
                else "text",
            )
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
        saved = max(0, len(original) - len(excerpt))
        if saved > 0:
            pending_compactions.append((index, item, key, excerpt, saved))
            candidate_saved += saved

    # Avoid busting the prompt cache for tiny savings waves even under budget pressure.
    min_required_savings = (
        _MIN_PRESSURE_COMPACTION_SAVINGS_CHARS
        if pressure
        else _MIN_COMPACTION_SAVINGS_CHARS
    )
    if pending_compactions and candidate_saved >= min_required_savings:
        for index, item, key, excerpt, saved in pending_compactions:
            compacted_excerpts[key] = excerpt
            compacted[index] = {**item, "output": excerpt}
            newly_saved += saved
            changed = True
    if newly_saved:
        run.request_state.setdefault("trace", []).append(
            {"event": "evidence_compacted", "characters_saved": newly_saved}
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
        return evidence_miss_message(state, evidence_id)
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
        "_evidence_meta",
        "_evidence_tombstones",
        "_evidence_source_records",
        "_evidence_batches",
        "_evidence_batched_calls",
        "_evidence_compacted_excerpts",
        "_read_tool_cache",
        "_fetch_urls_page_cache",
        "_mcp_content_outputs",
        "_playground_attachments",
    ):
        cached = state.pop(key, None)
        if hasattr(cached, "clear"):
            cached.clear()
