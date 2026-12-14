"""Local, bounded and redacted analysis of request-scoped HAR attachments."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlsplit, urlunsplit

import ijson
from pydantic import BaseModel, Field

from src.agents.tools.secret_scratchpad import (
    encode_secret_reference,
    redact_known_secrets,
    redact_sensitive_tree,
    redact_text_secrets,
    store_secret,
)
from src.agents.tools.tool_def import ToolDef
from src.llm.evidence_compaction import store_evidence
from src.llm.run_context import current_request_context

logger = logging.getLogger(__name__)

_MAX_HAR_BYTES = 500 * 1024 * 1024
_MAX_BODY_CAPTURE_CHARS = 8_000
_MAX_BODY_OUTPUT_CHARS = 1_200
_SECRET_REF_RE = re.compile(r"\{\{secret:[A-Za-z0-9_.-]+(?:\|(?:url|path))?\}\}")
_SECRET_KEY = re.compile(
    r"(?:auth|cookie|token|secret|password|passwd|email|phone|user.?id|device.?id|"
    r"profile|address|session|jwt|hid|pid|authorization|credential|sm.?ctx|state)",
    re.IGNORECASE,
)
_NON_SECRET_KEY = re.compile(
    r"(?i)^(?:(?:next_?|prev_?|previous_?|continuation_?)?page_?token|next_?token|"
    r"(?:is_?)?token_?(?:type|status|ttl|expir\w*|count|usage|budget|limit|rate|tenant|refreshed|valid))$",
)
_REQUEST_ID_HEADERS = {
    "x-request-id",
    "x-hs-request-id",
    "x-correlation-id",
    "x-trace-id",
    "traceparent",
}
_HAR_ROOT = "log.entries.item"
_HAR_SCALAR_FIELDS = {
    "startedDateTime": "started_at",
    "time": "time_ms",
    "request.method": "method",
    "request.url": "url",
    "response.status": "status",
    "response.statusText": "status_text",
    "response.content.mimeType": "mime_type",
    "response.content.size": "body_size",
}
_HAR_BODY_FIELDS = {"request.postData.text", "response.content.text"}


class HarAnalysisInput(BaseModel):
    filenames: list[str] = Field(
        default_factory=list,
        description=(
            "Exact attached HAR filenames to inspect. Omit to inspect all HAR files "
            "attached to the current request."
        ),
    )
    url_contains: str = Field(
        default="",
        description="Optional substring to match against request URLs before redaction.",
    )
    method: str = Field(default="", description="Optional HTTP method filter.")
    statuses: list[int] = Field(
        default_factory=list,
        description="Optional exact HTTP status codes to include.",
    )
    errors_only: bool = Field(
        default=True,
        description="When true, include failed HTTP requests (status 0 or 400+).",
    )
    include_bodies: bool = Field(
        default=False,
        description=(
            "Include small text/JSON body excerpts after sensitive-field redaction into "
            "the secret clipboard ({{secret:...}}). Large and base64 bodies are omitted."
        ),
    )
    offset: int = Field(default=0, ge=0, description="Result offset per HAR file.")
    limit: int = Field(
        default=30,
        ge=1,
        le=100,
        description="Page size per HAR file. Continue with next_offset to inspect more.",
    )


def create_har_analysis_tools() -> list[ToolDef]:
    def analyze_har_attachments(
        filenames: list[str] | None = None,
        url_contains: str = "",
        method: str = "",
        statuses: list[int] | None = None,
        errors_only: bool = True,
        include_bodies: bool = False,
        offset: int = 0,
        limit: int = 30,
    ) -> str:
        state = current_request_context.get().request_state
        attachments = state.get("_local_attachments", {})
        if not isinstance(attachments, dict) or not attachments:
            return "No locally downloaded attachments are available in this request."

        requested = set(filenames or [])
        selected = [
            (name, item)
            for name, item in attachments.items()
            if (not requested or name in requested)
            and str(name).lower().endswith(".har")
        ]
        if requested:
            missing = sorted(requested - {name for name, _ in selected})
            if missing:
                return (
                    "These exact HAR filenames are not available locally: "
                    + ", ".join(missing)
                )
        if not selected:
            names = ", ".join(
                name for name in attachments if str(name).lower().endswith(".har")
            )
            return (
                "No HAR files are available. "
                f"Available HAR filenames: {names or 'none'}."
            )

        results = []
        for file_idx, (name, item) in enumerate(selected, 1):
            path = Path(str(item.get("path") or ""))
            try:
                if path.stat().st_size > _MAX_HAR_BYTES:
                    results.append(
                        {
                            "filename": name,
                            "error": "HAR exceeds the 500 MiB analysis limit.",
                        }
                    )
                    continue
                results.append(
                    _analyze_har(
                        name,
                        path,
                        state=state,
                        file_prefix=f"har{file_idx}",
                        url_contains=url_contains,
                        method=method,
                        statuses=set(statuses or []),
                        errors_only=errors_only,
                        include_bodies=include_bodies,
                        offset=offset,
                        limit=limit,
                    )
                )
            except Exception as exc:
                logger.info(
                    "[har_analysis] could not parse attachment %s (%s)",
                    name,
                    type(exc).__name__,
                )
                results.append(
                    {
                        "filename": name,
                        "error": (
                            "Could not parse this file as a HAR. Check that it is a "
                            "complete HAR/JSON export."
                        ),
                    }
                )
        payload: dict[str, Any] = {"files": results}
        rendered = json.dumps(payload, ensure_ascii=False)
        har_names = ", ".join(
            str(r.get("filename") or "har") for r in results if isinstance(r, dict)
        )[:80]
        total_matches = sum(
            int(r.get("total_matches") or 0)
            for r in results
            if isinstance(r, dict) and "error" not in r
        )
        har_eid = (
            "har:"
            + hashlib.sha256(rendered.encode("utf-8", errors="replace")).hexdigest()[
                :16
            ]
        )
        stored_eid = store_evidence(
            state,
            har_eid,
            payload,
            source_tool="analyze_har_attachments",
            summary=(
                f"{har_names} | matches={total_matches} "
                f"(errors_only={errors_only}, url={url_contains or '*'}, offset={offset})"
            ),
            content_type="json",
        )
        if stored_eid:
            payload["evidence_id"] = stored_eid
        return json.dumps(payload, ensure_ascii=False)

    return [
        ToolDef(
            name="analyze_har_attachments",
            description=(
                "Analyze HAR attachments locally without sending the raw file "
                "to the model. Start with errors_only=true, then filter by endpoint, "
                "method or status; inspect additional pages using next_offset. "
                "Complete request and response headers are returned, with cookies, "
                "auth headers, tokens, query secrets, and sensitive body fields stored "
                "in the local secret clipboard as `{{secret:...}}` references (usable "
                "locally by run_local_python without exposing raw values). Parsed "
                "results are also saved in the conversation KV evidence store under "
                "`evidence_id` so follow-up turns can inspect them via "
                "read_investigation_evidence, process_investigation_evidence, or "
                "run_local_python even after the original attachment is no longer attached. "
                "Bodies are omitted unless requested and small enough to inspect safely."
            ),
            func=analyze_har_attachments,
            args_schema=HarAnalysisInput,
            agent_roles=["core"],
        )
    ]


def _analyze_har(
    filename: str,
    path: Path,
    *,
    state: dict[str, Any] | None = None,
    file_prefix: str = "har1",
    url_contains: str,
    method: str,
    statuses: set[int],
    errors_only: bool,
    include_bodies: bool,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    status_counts: Counter[str] = Counter()
    total_entries = 0
    total_matches = 0
    selected: list[dict[str, Any]] = []
    normalized_method = method.strip().upper()
    normalized_url_filter = url_contains.casefold()

    with path.open("rb") as source:
        for entry in _har_entries(source, include_bodies):
            total_entries += 1
            status = int(entry.get("status") or 0)
            status_counts[str(status)] += 1
            if (
                normalized_url_filter
                and normalized_url_filter not in str(entry.get("url") or "").casefold()
            ):
                continue
            if (
                normalized_method
                and str(entry.get("method") or "").upper() != normalized_method
            ):
                continue
            if statuses and status not in statuses:
                continue
            if errors_only and status not in {0} and status < 400:
                continue

            match_number = total_matches
            total_matches += 1
            if match_number < offset or len(selected) >= limit:
                continue
            selected.append(
                _render_entry(
                    entry,
                    include_bodies,
                    state=state,
                    prefix=f"{file_prefix}.e{total_entries}",
                )
            )

    next_offset = (
        offset + len(selected) if offset + len(selected) < total_matches else None
    )
    return {
        "filename": filename,
        "total_entries": total_entries,
        "total_matches": total_matches,
        "status_counts": dict(sorted(status_counts.items())),
        "filters": {
            "url_contains": url_contains or None,
            "method": normalized_method or None,
            "statuses": sorted(statuses) or None,
            "errors_only": errors_only,
        },
        "offset": offset,
        "next_offset": next_offset,
        "entries": selected,
    }


def _har_entries(source, include_bodies: bool):
    current: dict[str, Any] | None = None
    last_header_name = ""
    for prefix, event, value in ijson.parse(source):
        if prefix == _HAR_ROOT and event == "start_map":
            current = {}
            last_header_name = ""
            continue
        if prefix == _HAR_ROOT and event == "end_map":
            if current is not None:
                yield current
            current = None
            continue
        if current is None or not prefix.startswith(_HAR_ROOT + "."):
            continue
        last_header_name = _record_har_value(
            current,
            prefix[len(_HAR_ROOT) + 1 :],
            event,
            value,
            include_bodies,
            last_header_name,
        )


def _record_har_value(
    current: dict[str, Any],
    suffix: str,
    event: str,
    value: Any,
    include_bodies: bool,
    last_header_name: str,
) -> str:
    if event not in {"string", "number", "boolean", "null"}:
        return last_header_name
    target = _HAR_SCALAR_FIELDS.get(suffix)
    if target:
        current[target] = value
    elif suffix in {"request.headers.item.name", "response.headers.item.name"}:
        return str(value).strip().lower()
    elif suffix in {"request.headers.item.value", "response.headers.item.value"}:
        _record_header(
            current,
            "request_headers" if suffix.startswith("request.") else "response_headers",
            last_header_name,
            value,
        )
        return ""
    elif include_bodies and suffix in _HAR_BODY_FIELDS:
        _record_body(current, suffix, value)
    elif suffix == "response.content.encoding":
        current["response_encoding"] = str(value).lower()
    return last_header_name


def _record_header(
    current: dict[str, Any], bucket: str, header_name: str, value: Any
) -> None:
    if not header_name or header_name.startswith(":"):
        return
    text_val = str(value) if value is not None else ""
    current.setdefault(bucket, {})[header_name] = text_val
    if header_name in _REQUEST_ID_HEADERS:
        current.setdefault("request_ids", {})[header_name] = text_val[:200]


def _record_body(current: dict[str, Any], suffix: str, value: Any) -> None:
    if not isinstance(value, str) or len(value) > _MAX_BODY_CAPTURE_CHARS:
        return
    field_name = "request_body" if suffix.startswith("request.") else "response_body"
    current[field_name] = value


def _is_secret_key(key: str) -> bool:
    if not key or _NON_SECRET_KEY.match(key):
        return False
    return bool(_SECRET_KEY.search(key))


def _redact_headers(
    headers: dict[str, str], state: dict[str, Any] | None, prefix: str
) -> dict[str, str]:
    if not headers:
        return {}
    if state is not None:
        redacted = redact_sensitive_tree(headers, state, prefix)
        out: dict[str, str] = {}
        for k, v in redacted.items():
            text_v = str(v).strip()
            if _SECRET_REF_RE.fullmatch(text_v):
                out[k] = text_v
            elif _is_secret_key(k) and text_v:
                out[k] = store_secret(state, f"{prefix}.{k}", text_v)
            else:
                out[k] = redact_text_secrets(text_v, state, f"{prefix}.{k}")[:240]
        return out
    return {
        k: "{{secret:unavailable}}" if _is_secret_key(k) else str(v)[:240]
        for k, v in headers.items()
    }


def _render_entry(
    entry: dict[str, Any],
    include_bodies: bool,
    *,
    state: dict[str, Any] | None = None,
    prefix: str = "har1.e1",
) -> dict[str, Any]:
    rendered = {
        key: entry.get(key)
        for key in (
            "started_at",
            "method",
            "status",
            "status_text",
            "time_ms",
            "mime_type",
            "body_size",
        )
        if entry.get(key) is not None
    }
    rendered["url"] = _redact_url(
        str(entry.get("url") or ""), state=state, prefix=f"{prefix}.url"
    )
    if entry.get("request_ids"):
        rendered["request_ids"] = entry["request_ids"]
    if entry.get("request_headers"):
        rendered["request_headers"] = _redact_headers(
            entry["request_headers"], state, f"{prefix}.req.header"
        )
    if entry.get("response_headers"):
        rendered["response_headers"] = _redact_headers(
            entry["response_headers"], state, f"{prefix}.resp.header"
        )
    if include_bodies:
        encoding = entry.get("response_encoding")
        for field in ("request_body", "response_body"):
            body = entry.get(field)
            if not body:
                continue
            if field == "response_body" and encoding == "base64":
                rendered[field] = "[omitted: base64 payload]"
            else:
                rendered[field] = _redact_body(
                    body, state=state, prefix=f"{prefix}.{field}"
                )
    return rendered


def _redact_url(
    value: str, *, state: dict[str, Any] | None = None, prefix: str = "har.url"
) -> str:
    parts = urlsplit(value)
    query_parts = []
    for key, item in parse_qsl(parts.query, keep_blank_values=True):
        if _is_secret_key(key) and item:
            if state is not None:
                ref = store_secret(state, f"{prefix}.query.{key.lower()}", item)
                encoded = (
                    encode_secret_reference(ref, "url")
                    if ref
                    else "{{secret:unavailable}}"
                )
            else:
                encoded = "{{secret:unavailable}}"
            query_parts.append(f"{quote_plus(key)}={encoded}")
        else:
            safe_val = (
                redact_text_secrets(item[:200], state, f"{prefix}.query.{key.lower()}")
                if state is not None
                else item[:200]
            )
            query_parts.append(
                f"{quote_plus(key)}={safe_val if _SECRET_REF_RE.fullmatch(safe_val) else quote_plus(safe_val)}"
            )
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, "&".join(query_parts), "")
    )


def _redact_body(
    value: str, *, state: dict[str, Any] | None = None, prefix: str = "har.body"
) -> str:
    if len(value) > _MAX_BODY_CAPTURE_CHARS:
        return "[omitted: body exceeds excerpt limit]"
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        redacted = redact_text_secrets(value, state, prefix)
    else:
        redacted = json.dumps(
            _redact_json(parsed, state=state, prefix=prefix),
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if state is not None:
        redacted = str(redact_known_secrets(redacted, state))
    if len(redacted) > _MAX_BODY_OUTPUT_CHARS:
        return redacted[:_MAX_BODY_OUTPUT_CHARS] + "…[excerpt truncated]"
    return redacted


def _redact_json(
    value: Any, *, state: dict[str, Any] | None = None, prefix: str = "har.body"
) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = str(key)
            if (
                _is_secret_key(name)
                and item is not None
                and not isinstance(item, (bool, dict, list))
                and not _SECRET_REF_RE.fullmatch(str(item).strip())
            ):
                result[name] = (
                    store_secret(state, f"{prefix}.{name}", item)
                    if state is not None
                    else "{{secret:unavailable}}"
                )
            else:
                result[name] = _redact_json(
                    item, state=state, prefix=f"{prefix}.{name}"
                )
        return result
    if isinstance(value, list):
        return [
            _redact_json(item, state=state, prefix=f"{prefix}.{idx}")
            for idx, item in enumerate(value[:100])
        ]
    if isinstance(value, str):
        return redact_text_secrets(value, state, prefix)[:2_000]
    return value
