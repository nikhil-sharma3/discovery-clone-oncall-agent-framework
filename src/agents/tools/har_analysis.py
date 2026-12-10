"""Local, bounded and redacted analysis of request-scoped HAR attachments."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import ijson
from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context

logger = logging.getLogger(__name__)

_MAX_HAR_BYTES = 500 * 1024 * 1024
_MAX_BODY_CAPTURE_CHARS = 8_000
_MAX_BODY_OUTPUT_CHARS = 1_200
_SECRET_KEY = re.compile(
    r"(?:auth|cookie|token|secret|password|passwd|email|phone|user.?id|device.?id|"
    r"profile|address|session|jwt|hid|pid|authorization|credential|sm.?ctx)",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_LONG_NUMBER = re.compile(r"(?<!\d)\d{7,}(?!\d)")
_UUID = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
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
            "attached to the current Slack request."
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
            "Include small text/JSON body excerpts after sensitive-field redaction. "
            "Large and base64 bodies are omitted."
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
        for name, item in selected:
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
        return json.dumps({"files": results}, ensure_ascii=False)

    return [
        ToolDef(
            name="analyze_har_attachments",
            description=(
                "Analyze Slack HAR attachments locally without sending the raw file "
                "to the model. Start with errors_only=true, then filter by endpoint, "
                "method or status; inspect additional pages using next_offset. "
                "Only request/correlation ID headers are returned. Cookies, auth "
                "headers, token-like query values and sensitive JSON fields are "
                "redacted. Bodies are omitted unless requested and small enough to "
                "inspect safely. For a comparison, pass all relevant HAR filenames "
                "in one call."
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
            selected.append(_render_entry(entry, include_bodies))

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
        "note": (
            "Bodies are redacted excerpts; response headers other than request IDs "
            "are omitted."
        ),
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
    elif suffix.endswith("headers.item.name"):
        return str(value).strip().lower()
    elif suffix.endswith("headers.item.value"):
        _record_request_id(current, last_header_name, value)
        return ""
    elif include_bodies and suffix in _HAR_BODY_FIELDS:
        _record_body(current, suffix, value)
    elif suffix == "response.content.encoding":
        current["response_encoding"] = str(value).lower()
    return last_header_name


def _record_request_id(current: dict[str, Any], header_name: str, value: Any) -> None:
    if header_name in _REQUEST_ID_HEADERS:
        current.setdefault("request_ids", {})[header_name] = str(value)[:200]


def _record_body(current: dict[str, Any], suffix: str, value: Any) -> None:
    if not isinstance(value, str) or len(value) > _MAX_BODY_CAPTURE_CHARS:
        return
    field_name = "request_body" if suffix.startswith("request.") else "response_body"
    current[field_name] = value


def _render_entry(entry: dict[str, Any], include_bodies: bool) -> dict[str, Any]:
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
    rendered["url"] = _redact_url(str(entry.get("url") or ""))
    if entry.get("request_ids"):
        rendered["request_ids"] = entry["request_ids"]
    if include_bodies:
        encoding = entry.get("response_encoding")
        for field in ("request_body", "response_body"):
            body = entry.get(field)
            if not body:
                continue
            if field == "response_body" and encoding == "base64":
                rendered[field] = "[omitted: base64 payload]"
            else:
                rendered[field] = _redact_body(body)
    return rendered


def _redact_url(value: str) -> str:
    parts = urlsplit(value)
    path_segments = []
    for segment in parts.path.split("/"):
        if _UUID.fullmatch(segment) or _LONG_NUMBER.fullmatch(segment):
            path_segments.append("<id>")
        else:
            path_segments.append(segment)
    query = []
    for key, item in parse_qsl(parts.query, keep_blank_values=True):
        query.append((key, "[REDACTED]" if _SECRET_KEY.search(key) else item[:200]))
    return urlunsplit(
        (parts.scheme, parts.netloc, "/".join(path_segments), urlencode(query), "")
    )


def _redact_body(value: str) -> str:
    if len(value) > _MAX_BODY_CAPTURE_CHARS:
        return "[omitted: body exceeds excerpt limit]"
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        redacted = _BEARER.sub("Bearer [REDACTED]", value)
        redacted = _EMAIL.sub("[REDACTED_EMAIL]", redacted)
        redacted = _LONG_NUMBER.sub("[REDACTED_NUMBER]", redacted)
    else:
        redacted = json.dumps(
            _redact_json(parsed), ensure_ascii=False, separators=(",", ":")
        )
    if len(redacted) > _MAX_BODY_OUTPUT_CHARS:
        return redacted[:_MAX_BODY_OUTPUT_CHARS] + "…[excerpt truncated]"
    return redacted


def _redact_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: "[REDACTED]" if _SECRET_KEY.search(str(key)) else _redact_json(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_json(item) for item in value[:100]]
    if isinstance(value, str):
        safe = _BEARER.sub("Bearer [REDACTED]", value)
        safe = _EMAIL.sub("[REDACTED_EMAIL]", safe)
        return _LONG_NUMBER.sub("[REDACTED_NUMBER]", safe)[:2_000]
    return value
