from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from pydantic import BaseModel, Field

from src.agents.tools.tool_def import ToolDef
from src.llm.run_context import current_request_context

_PER_URL_MAX_CHARS = 20_000
_BATCH_TOTAL_MAX_CHARS = 60_000
_FETCH_TIMEOUT_S = 10
_MAX_PARALLEL = 4
_API_RETURNED_URLS_KEY = "_api_returned_urls"
_ALLOWED_HOST_SUFFIXES = ("hotstar-labs.com",)
_REDACT_PARAMS = {
    "request_id",
    "user_id",
    "device_id",
    "device_idfa",
    "device_aaid",
    "device_msid",
    "device_lat",
    "user_lat",
    "user_segment",
    "device_ifa",
    "ifa",
    "mac",
    "mac1",
}
_TRUNCATION_NOTICE = "\n\n[... truncated: response exceeded {per_url} chars, showing first {per_url} of {total} chars ...]"


class FetchUrlsInput(BaseModel):
    urls: list[str] = Field(
        description=(
            "List of fully-qualified URLs to fetch. Every URL must exactly match "
            "a URL returned by a successful mapped API-tool call earlier in the "
            "same request or be on hotstar-labs.com or one of its subdomains. "
            "Model-generated, documentation-derived, hardcoded, and cross-request "
            "URLs outside that domain are rejected. Maximum 10 URLs per call."
        ),
    )
    max_chars_per_url: int = Field(
        default=_PER_URL_MAX_CHARS,
        description=(
            "Per-URL response cap in characters. Default 20000. Responses "
            "longer than this are truncated. Set lower (e.g. 4000) when "
            "you only need a quick pass/fail signal."
        ),
    )
    timeout_seconds: int = Field(
        default=_FETCH_TIMEOUT_S,
        description="HTTP timeout per URL. Default 10s.",
    )


def _redact_url(url: str) -> str:
    parts = urlsplit(url)
    if not parts.query:
        return url
    query = urlencode(
        [
            (key, f"{value[:4]}…({len(value)}c)") if key.lower() in _REDACT_PARAMS and value else (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
        ]
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    notice = _TRUNCATION_NOTICE.format(per_url=max_chars, total=len(text))
    return text[:max_chars] + notice, True


def _canonical_http_url(value: str) -> str | None:
    try:
        parts = urlsplit(value.strip())
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return None
        if parts.username is not None or parts.password is not None or parts.fragment:
            return None
        netloc = parts.netloc.lower()
    except ValueError:
        return None
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, ""))


def _authorized_urls() -> set[str]:
    context = current_request_context.get(None)
    if context is None:
        return set()
    values = context.request_state.get(_API_RETURNED_URLS_KEY, set())
    return set(values) if isinstance(values, (set, list, tuple)) else set()


def _validate_url(url: str, authorized_urls: set[str]) -> str | None:
    canonical = _canonical_http_url(url)
    if canonical is None:
        return f"invalid HTTP(S) URL: {url}"
    parts = urlsplit(canonical)
    hostname = (parts.hostname or "").lower().rstrip(".")
    is_hotstar_labs = any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in _ALLOWED_HOST_SUFFIXES
    )
    if canonical not in authorized_urls and not is_hotstar_labs:
        return (
            "URL is not authorized for this request because it was not returned "
            "by a successful mapped API-tool call or is outside hotstar-labs.com: "
            f"{url}"
        )
    return None


def _fetch_one(
    url: str,
    timeout: int,
    authorized_urls: set[str] | None = None,
) -> dict[str, Any]:
    allowed = authorized_urls if authorized_urls is not None else set()
    validation_error = _validate_url(url, allowed)
    if validation_error:
        return {
            "url": url,
            "ok": False,
            "error": validation_error,
        }
    try:
        response = requests.get(
            url,
            headers={"Accept": "application/json, text/xml, */*"},
            timeout=timeout,
            allow_redirects=False,
        )
        body = response.text
        content_type = response.headers.get("Content-Type", "")
        return {
            "url_redacted": _redact_url(url),
            "ok": response.ok,
            "status": response.status_code,
            "content_type": content_type.split(";")[0].strip() or None,
            "body_len": len(body),
            "body": body,
        }
    except Exception as exc:
        if isinstance(exc, requests.Timeout):
            error = f"timeout after {timeout}s"
        elif isinstance(exc, requests.RequestException):
            error = str(exc)[:300]
        else:
            error = repr(exc)[:300]
        return {
            "url_redacted": _redact_url(url),
            "ok": False,
            "error": error,
        }


def _render_results(results: list[dict[str, Any]], skipped: int) -> str:
    return json.dumps(
        {
            "fetched": len(results),
            "skipped_oversized": skipped,
            "results": results,
        },
        ensure_ascii=False,
        indent=2,
    )


def _fetch_urls(
    urls: list[str],
    max_chars_per_url: int = _PER_URL_MAX_CHARS,
    timeout_seconds: int = _FETCH_TIMEOUT_S,
    authorized_urls: set[str] | None = None,
) -> str:
    if not urls:
        return "Error: urls list is empty"
    if len(urls) > 10:
        return f"Error: too many URLs ({len(urls)}); max 10 per call"

    allowed = _authorized_urls() if authorized_urls is None else authorized_urls
    max_chars = max(200, min(max_chars_per_url, _PER_URL_MAX_CHARS))
    timeout = max(1, min(timeout_seconds, 30))
    with ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, len(urls))) as pool:
        fetched = list(pool.map(lambda url: _fetch_one(url, timeout, allowed), urls))

    results: list[dict[str, Any]] = []
    skipped = 0
    for result in fetched:
        body = result.get("body")
        if isinstance(body, str):
            result["body"], result["truncated"] = _truncate(body, max_chars)
        trial = _render_results([*results, result], len(fetched))
        if len(trial) <= _BATCH_TOTAL_MAX_CHARS:
            results.append(result)
        else:
            skipped += 1
    return _render_results(results, skipped)


def create_url_tools() -> list:
    return [
        ToolDef(
            name="fetch_urls",
            description=(
                "Fetch a list of fully-qualified HTTP(S) URLs in parallel and "
                "return the responses. A URL is accepted when the exact URL "
                "was returned by a successful mapped API-tool call earlier in "
                "this request or it is on hotstar-labs.com or its subdomains. "
                "Documentation-derived, model-generated, hardcoded, and "
                "cross-request URLs outside that domain are rejected. "
                "Redirects are not followed. "
                "For decision-filter analysis, prefer diagnosApiUrls rather than "
                "decisionUrls. Constraints: max 10 URLs per call, max 20 000 chars "
                "per response, max 60 000 chars total. Sensitive query parameters "
                "are redacted in output. HTTP timeout 10s per URL."
            ),
            func=_fetch_urls,
            args_schema=FetchUrlsInput,
            agent_roles=[
                "pcomp",
                "gql_router",
                "layout_service",
                "auth_services",
                "deployment",
                "launchdarkly",
                "atlassian",
                "coralogix",
                "core",
            ],
        ),
    ]
