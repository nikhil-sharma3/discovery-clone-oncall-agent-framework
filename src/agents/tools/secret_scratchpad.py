"""Request-local secret storage for tool-to-tool use without model exposure."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, quote_plus, unquote, unquote_plus, urlsplit, urlunsplit

logger = logging.getLogger(__name__)
_CLIPBOARD_BLOB_PREFIX = "v1:"
_CLIPBOARD_KEY_ENV = "SECRET_CLIPBOARD_KEY"

_STATE_KEY = "_local_secret_scratchpad"
_SECRET_REF = re.compile(r"\{\{secret:([A-Za-z0-9_.-]+)(\|(url|path))?\}\}")
_MAX_SECRET_VALUES = 2_048
_MAX_SECRET_VALUE_CHARS = 65_536
_MAX_SECRET_TOTAL_CHARS = 2_097_152
_MAX_SECRET_TOMBSTONES = 512
_MIN_REDACT_CHARS = 4
_UNAVAILABLE_REF = "{{secret:unavailable}}"
_NON_SECRET_LITERAL_VALUES = frozenset(
    {
        "null",
        "none",
        "nil",
        "true",
        "false",
        "empty",
        "undefined",
        "unknown",
        "redacted",
        "omitted",
        "string",
        "int",
        "integer",
        "float",
        "double",
        "number",
        "boolean",
        "bool",
        "id",
        "uuid",
        "json",
        "object",
        "array",
        "list",
        "map",
        "any",
        "void",
        "unit",
        "bytes",
        "long",
        "short",
        "char",
        "datetime",
        "date",
        "time",
        "timestamp",
        "url",
        "uri",
        "scalar",
        "enum",
        "input",
        "type",
        "interface",
        "union",
    }
)
_SCHEMA_TYPE_WRAPPER_RE = re.compile(r"^\[*([A-Za-z_][A-Za-z0-9_]*)[!\]]*$")
_SECRET_FIELD = re.compile(
    r"(?i)(token|password|passwd|secret|credential|authorization|cookie|"
    r"api[_-]?key|signature|\bsig\b|jwt|\bsession(?:_?(?:id|key|token|secret))?\b|"
    r"(?:^|_)state$|code_verifier|"
    r"client_secret|private_key|x-bf-vk|email|phone|mobile|msisdn|"
    r"\bfirst_?name\b|\blast_?name\b|\bfname\b|\blname\b|"
    r"\bhid\b|\bpid\b|\bfpid\b|\bext_?auth_?id\b|"
    r"\buser_?id\b|\bprofile_?id\b|\bdevice_?id\b|\bservice_?entity_?id\b|\bip_?address\b)"
)
_NON_SECRET_FIELD = re.compile(
    r"(?i)^(?:"
    r"(?:next_?|prev_?|previous_?|continuation_?)?page_?token|"
    r"(?:pagination|cursor)_?token|"
    r"next_?token|"
    r"(?:input|output|total|cached|cache_write|cache_read|reasoning|max_input)_?tokens?|"
    r"(?:is_?)?token_?(?:type|status|ttl|expir\w*|count|usage|budget|limit|rate|tenant|refreshed|valid|version|format|kind|issuer|audience|scope|alg(?:orithm)?)|"
    r"(?:page|degradation|rollout|lifecycle|widget|space|entity|pod|deployment|"
    r"circuit|breaker|circuit_breaker|cache|build|job|task|run|check|filter|"
    r"request|response|target|review|draft|live|desired|current|observed|actual)_?state|"
    r"state_?machine|"
    r"sessions?_?(?:count|timeout|ttl|mode|type|status|platform|source)|"
    r"cookie_?(?:consent|policy|banner|name|domain|path|same_?site|secure|http_?only)|"
    r"(?:error|crash|method|type|function|stack)_?signature|"
    r"(?:available_)?secret_?(?:keys?|refs?|names?|count)|"
    r"is_?(?:email|phone|mobile|user)_?\w*"
    r")$"
)
_NON_SECRET_STATE_VALUES = frozenset(
    {
        "open",
        "closed",
        "merged",
        "active",
        "inactive",
        "running",
        "pending",
        "queued",
        "completed",
        "succeeded",
        "failed",
        "error",
        "cancelled",
        "canceled",
        "aborted",
        "healthy",
        "unhealthy",
        "degraded",
        "enabled",
        "disabled",
        "on",
        "off",
        "draft",
        "published",
        "ready",
        "not_ready",
        "stale",
        "hit",
        "miss",
        "expired",
        "valid",
        "invalid",
        "in_progress",
        "checked",
        "supported",
        "unreviewed",
    }
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_AUTH_SCHEME_WORDS = frozenset(
    {
        "bearer",
        "basic",
        "digest",
        "oauth",
        "hmac",
        "aws4-hmac-sha256",
        "ntlm",
        "negotiate",
    }
)
_INLINE_SECRET_RE = re.compile(
    r'(?i)(["\']?(?:(?:access|refresh|id|auth|user|csrf|xsrf|oauth|bearer|session)'
    r"[_-]?token|token|authorization|cookie|set-cookie|password|passwd|secret|credential|"
    r"jwt|session[_-]?id|code_verifier|api[_-]?key|private[_-]?key|x-bf-vk)"
    r'["\']?\s*[:=]\s*["\']?)([^"\'&,;\s}\]]+)'
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9._-]+\.[A-Za-z0-9._-]+\b")
_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE
)
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9])\+\d{1,3}[\s\-()]?\d[\d\s\-()]{6,}\d(?![A-Za-z0-9])"
)
_URL_RE = re.compile(r'https?://[^\s<>"\'`]+', re.IGNORECASE)
_URL_SECRET_PARAM_RE = re.compile(r"([?&])([^=&#]+)=([^&#]*)")


def _is_non_secret_schema_or_placeholder(value: str) -> bool:
    """Exclude GraphQL/JSON schema type annotations (e.g. String!, [ID]!) and common literals."""
    stripped = value.strip()
    if not stripped or len(stripped) < _MIN_REDACT_CHARS:
        return True
    lowered = stripped.lower()
    if lowered in _NON_SECRET_LITERAL_VALUES:
        return True
    # GraphQL / OpenAPI / Protobuf type annotations like String!, [String!], Int!, Boolean!
    type_match = _SCHEMA_TYPE_WRAPPER_RE.fullmatch(stripped)
    if type_match and type_match.group(1).lower() in _NON_SECRET_LITERAL_VALUES:
        return True
    # Placeholder markers like <token>, ${TOKEN}, [redacted]
    if (
        (stripped.startswith("<") and stripped.endswith(">"))
        or (stripped.startswith("[") and stripped.endswith("]"))
        or (stripped.startswith("${") and stripped.endswith("}"))
    ):
        return True
    return False


def encode_secret_reference(reference: str, mode: str | None = None) -> str:
    """Add a local URL encoding hint without hand-building reference syntax."""
    match = _SECRET_REF.fullmatch(reference)
    if match is None or mode not in {"url", "path"}:
        return reference
    return f"{{{{secret:{match.group(1)}|{mode}}}}}"


def _effective_state(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if state is not None:
        return state
    try:
        from src.llm.run_context import current_request_context

        ctx = current_request_context.get(None)
        if ctx is not None and isinstance(getattr(ctx, "request_state", None), dict):
            return ctx.request_state
    except Exception:
        pass
    return None


def scratchpad(state: dict[str, Any]) -> dict[str, Any]:
    pad = state.setdefault(
        _STATE_KEY, {"values": {}, "user_urls": set(), "tombstones": {}}
    )
    if "tombstones" not in pad or not isinstance(pad.get("tombstones"), dict):
        pad["tombstones"] = {}
    return pad


def _record_secret_tombstone(
    state: dict[str, Any],
    key: str,
    *,
    reason: str,
) -> None:
    if not key:
        return
    pad = scratchpad(state)
    tombstones = pad["tombstones"]
    tombstones.pop(key, None)
    tombstones[key] = {
        "reason": str(reason or "invalidated")[:32],
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    while len(tombstones) > _MAX_SECRET_TOMBSTONES:
        tombstones.pop(next(iter(tombstones)))


def secret_tombstone(state: dict[str, Any] | None, key: str) -> dict[str, Any] | None:
    if not isinstance(state, dict) or not key:
        return None
    pad = state.get(_STATE_KEY)
    if not isinstance(pad, dict):
        return None
    tombstones = pad.get("tombstones")
    if not isinstance(tombstones, dict):
        return None
    entry = tombstones.get(key)
    return dict(entry) if isinstance(entry, dict) else None


def invalidate_secret(
    state: dict[str, Any],
    key: str,
    *,
    reason: str = "invalidated",
) -> bool:
    """Remove a secret from the clipboard and record a deterministic tombstone."""
    if not key:
        return False
    pad = scratchpad(state)
    values = pad.setdefault("values", {})
    existed = key in values
    values.pop(key, None)
    _record_secret_tombstone(state, key, reason=reason)
    if existed:
        pad["_version"] = pad.get("_version", 0) + 1
    return existed


def _collect_secret_refs(value: Any, found: set[str]) -> None:
    if isinstance(value, str):
        if "{{secret:" in value:
            for match in _SECRET_REF.finditer(value):
                found.add(match.group(1))
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and "{{secret:" in k:
                for match in _SECRET_REF.finditer(k):
                    found.add(match.group(1))
            _collect_secret_refs(v, found)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _collect_secret_refs(item, found)


def reconcile_secret_clipboard(
    state: dict[str, Any],
    *,
    live_roots: list[Any] | tuple[Any, ...] | None = None,
    sweep_unreferenced: bool = True,
    include_evidence_outputs: bool = True,
) -> dict[str, int]:
    """Deterministically mark-and-sweep unreferenced secrets and record tombstones.

    Scans surviving live_roots (messages/query/response/investigation_context),
    surviving evidence_store outputs, shared_findings, user_urls, and curl_commands.
    Swept keys are recorded in tombstones (never mutating historical text).
    """
    pad = state.get(_STATE_KEY)
    if not isinstance(pad, dict):
        return {"swept": 0, "kept": 0}
    values = pad.get("values")
    if not isinstance(values, dict) or not values:
        return {"swept": 0, "kept": 0}
    if not sweep_unreferenced:
        return {"swept": 0, "kept": len(values)}

    referenced: set[str] = set()
    if live_roots:
        _collect_secret_refs(live_roots, referenced)
    if include_evidence_outputs:
        _collect_secret_refs(state.get("_evidence_outputs"), referenced)
    _collect_secret_refs(state.get("_shared_findings"), referenced)
    _collect_secret_refs(state.get("_user_curl_commands"), referenced)
    _collect_secret_refs(pad.get("user_urls"), referenced)

    swept = 0
    for key in list(values.keys()):
        if key not in referenced:
            values.pop(key, None)
            _record_secret_tombstone(state, key, reason="swept")
            swept += 1
    if swept:
        pad["_version"] = pad.get("_version", 0) + 1
    return {"swept": swept, "kept": len(values)}


def _known_secrets_matcher(
    pad: dict[str, Any],
) -> tuple[re.Pattern[str] | None, dict[str, str]]:
    """Build and cache a single compiled regex for all stored secrets on this scratchpad.

    URL-encoded variants map to `|path` / `|url` references so `resolve_secret_refs`
    restores the exact original encoding bidirectionally.
    """
    values = pad.get("values") or {}
    if not values:
        return None, {}
    sig = (len(values), pad.get("_version", 0))
    cached = pad.get("_known_matcher_cache")
    if cached is not None and cached[0] == sig:
        return cached[1], cached[2]
    variant_to_ref: dict[str, str] = {}
    for key, secret in values.items():
        if (
            not secret
            or len(secret) < _MIN_REDACT_CHARS
            or _is_non_secret_schema_or_placeholder(secret)
            or secret.strip().lower() in _AUTH_SCHEME_WORDS
        ):
            continue
        raw_ref = f"{{{{secret:{key}}}}}"
        path_enc = quote(secret, safe="")
        url_enc = quote_plus(secret, safe="")
        variants = [(secret, raw_ref)]
        if path_enc != secret:
            variants.append((path_enc, f"{{{{secret:{key}|path}}}}"))
        if url_enc != secret and url_enc != path_enc:
            variants.append((url_enc, f"{{{{secret:{key}|url}}}}"))
        for variant, ref in variants:
            if (
                variant
                and len(variant) >= _MIN_REDACT_CHARS
                and variant not in variant_to_ref
            ):
                variant_to_ref[variant] = ref
    if not variant_to_ref:
        pad["_known_matcher_cache"] = (sig, None, {})
        return None, {}
    ordered = sorted(variant_to_ref, key=len, reverse=True)
    parts: list[str] = []
    for item in ordered:
        escaped = re.escape(item)
        # Guard short purely-alphanumeric secrets with word boundaries so e.g.
        # `pass` does not corrupt unrelated words like `password` or `bypass`.
        if len(item) < 8 and item.isalnum():
            parts.append(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])")
        else:
            parts.append(escaped)
    pattern = re.compile("|".join(parts))
    pad["_known_matcher_cache"] = (sig, pattern, variant_to_ref)
    return pattern, variant_to_ref


def store_secret(state: dict[str, Any], key: str, value: Any) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    text = str(value)
    stripped = text.strip()
    if _SECRET_REF.fullmatch(stripped):
        return stripped
    if stripped.lower() in _NON_SECRET_LITERAL_VALUES:
        return text
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:180]
    values = scratchpad(state)["values"]
    if len(text) > _MAX_SECRET_VALUE_CHARS:
        return _UNAVAILABLE_REF
    # Reuse an existing reference if this exact secret value is already stored,
    # preventing repeated log/response entries from exhausting the scratchpad cap.
    for existing_key, existing_val in values.items():
        if existing_val == text:
            return f"{{{{secret:{existing_key}}}}}"
    if key in values:
        base_key = key
        suffix = 2
        while True:
            tag = f"_{suffix}"
            candidate = f"{base_key[: 180 - len(tag)]}{tag}"
            if candidate not in values:
                key = candidate
                break
            suffix += 1
    current_total = sum(len(item) for item in values.values())
    if len(values) >= _MAX_SECRET_VALUES:
        return _UNAVAILABLE_REF
    new_total = current_total + len(text)
    if new_total > _MAX_SECRET_TOTAL_CHARS:
        return _UNAVAILABLE_REF
    values[key] = text
    pad = scratchpad(state)
    pad["tombstones"].pop(key, None)
    pad["_version"] = pad.get("_version", 0) + 1
    return f"{{{{secret:{key}}}}}"


def resolve_secret_refs(value: Any, state: dict[str, Any] | None = None) -> Any:
    target_state = _effective_state(state)
    values = (
        scratchpad(target_state).get("values", {}) if target_state is not None else {}
    )

    def resolve(text: str) -> str:
        def replace(match: re.Match) -> str:
            key = match.group(1)
            if key == "unavailable":
                raise ValueError(
                    "Secret value was not stored because it exceeded the request scratchpad limit."
                )
            if key not in values:
                tomb = secret_tombstone(target_state, key)
                if tomb is not None:
                    reason = tomb.get("reason") or "invalidated"
                    raise ValueError(
                        f"Secret '{key}' was {reason} from the clipboard. "
                        "Do not retry with this placeholder."
                    )
                raise ValueError(f"Unknown local secret reference: {key}")
            if match.group(3) == "url":
                return quote_plus(values[key], safe="")
            if match.group(3) == "path":
                return quote(values[key], safe="")
            return values[key]

        return _SECRET_REF.sub(replace, text)

    if isinstance(value, str):
        return resolve(value)
    if isinstance(value, dict):
        return {key: resolve_secret_refs(item, state) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_secret_refs(item, state) for item in value]
    return value


def resolve_known_secret_refs(value: Any, state: dict[str, Any] | None = None) -> Any:
    """Resolve all known {{secret:...}} refs back to actual values without failing on unknown refs."""
    target_state = _effective_state(state)
    values = (
        scratchpad(target_state).get("values", {}) if target_state is not None else {}
    )
    if not values:
        return value

    def resolve(text: str) -> str:
        def replace(match: re.Match) -> str:
            key = match.group(1)
            if key not in values:
                return match.group(0)
            if match.group(3) == "url":
                return quote_plus(values[key], safe="")
            if match.group(3) == "path":
                return quote(values[key], safe="")
            return values[key]

        return _SECRET_REF.sub(replace, text)

    if isinstance(value, str):
        return resolve(value)
    if isinstance(value, dict):
        return {
            key: resolve_known_secret_refs(item, state) for key, item in value.items()
        }
    if isinstance(value, list):
        return [resolve_known_secret_refs(item, state) for item in value]
    return value


def redact_known_secrets(value: Any, state: dict[str, Any]) -> Any:  # noqa: C901
    if isinstance(value, dict):
        return {key: redact_known_secrets(item, state) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_known_secrets(item, state) for item in value]
    if not isinstance(value, str) or len(value) < _MIN_REDACT_CHARS:
        return value
    pad = scratchpad(state)
    pattern, variant_to_ref = _known_secrets_matcher(pad)
    if pattern is None:
        return value
    if "{{secret:" not in value:
        return pattern.sub(lambda m: variant_to_ref[m.group(0)], value)
    protected_refs: dict[str, str] = {}

    def protect_reference(match: re.Match) -> str:
        marker = f"\x00SECRETREF{len(protected_refs)}\x00"
        protected_refs[marker] = match.group()
        return marker

    value = _SECRET_REF.sub(protect_reference, value)
    value = pattern.sub(lambda m: variant_to_ref[m.group(0)], value)
    for marker, reference in protected_refs.items():
        value = value.replace(marker, reference)
    return value


def _redact_url_secrets_in_text(
    url: str, state: dict[str, Any] | None, prefix: str
) -> str:
    target_state = _effective_state(state)
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    netloc = parts.netloc
    query = parts.query
    fragment = parts.fragment
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        if (
            userinfo
            and "\x00SEC_REF_" not in userinfo
            and not _SECRET_REF.fullmatch(userinfo.strip())
        ):
            ref = (
                store_secret(target_state, f"{prefix}.url.userinfo", userinfo)
                if target_state is not None
                else _UNAVAILABLE_REF
            )
            netloc = f"{ref}@{host}"

    def _replace_param(match: re.Match) -> str:
        encoded_orig = match.group(3)
        if (
            not encoded_orig
            or "\x00SEC_REF_" in encoded_orig
            or _SECRET_REF.fullmatch(encoded_orig.strip())
        ):
            return match.group(0)
        raw_key = unquote_plus(match.group(2))
        unquoted_pct = unquote(encoded_orig)
        unquoted_plus = unquote_plus(encoded_orig)
        if (
            not unquoted_plus
            or _NON_SECRET_FIELD.match(raw_key)
            or not _SECRET_FIELD.search(raw_key)
            or _is_non_secret_schema_or_placeholder(unquoted_plus)
        ):
            return match.group(0)
        # Choose the exact encoding mode that round-trips `encoded_orig` byte-for-byte.
        if encoded_orig == unquoted_pct and "+" not in encoded_orig:
            store_val = encoded_orig
            enc_mode = None
        elif encoded_orig == quote(unquoted_pct, safe=""):
            store_val = unquoted_pct
            enc_mode = "path"
        elif encoded_orig == quote_plus(unquoted_plus, safe=""):
            store_val = unquoted_plus
            enc_mode = "url"
        else:
            # Partially/custom-encoded value (e.g. unencoded `/` or `:` alongside `%20`):
            # store verbatim without a modifier so resolution restores the exact URL bytes.
            store_val = encoded_orig
            enc_mode = None
        ref = (
            store_secret(
                target_state, f"{prefix}.url.query.{raw_key.lower()}", store_val
            )
            if target_state is not None
            else _UNAVAILABLE_REF
        )
        if target_state is not None and ref and enc_mode is not None:
            ref = encode_secret_reference(ref, enc_mode)
        return f"{match.group(1)}{match.group(2)}={ref}"

    if query:
        query = _URL_SECRET_PARAM_RE.sub(_replace_param, f"?{query}")[1:]
    if (
        fragment
        and "\x00SEC_REF_" not in fragment
        and not _SECRET_REF.fullmatch(fragment.strip())
    ):
        if "=" in fragment and not re.fullmatch(r"[A-Za-z0-9+/=_-]+", fragment):
            fragment = re.sub(r"(^|&)([^=&#]+)=([^&#]*)", _replace_param, fragment)
        elif (
            _JWT_RE.search(fragment)
            or _EMAIL_RE.search(fragment)
            or re.search(r"[+/=]", fragment)
            or re.fullmatch(r"[A-Za-z0-9]{20,}", fragment)
        ):
            fragment = (
                store_secret(target_state, f"{prefix}.url.fragment", fragment)
                if target_state is not None
                else _UNAVAILABLE_REF
            )
    return urlunsplit((parts.scheme, netloc, parts.path, query, fragment))


def redact_text_secrets(text: str, state: dict[str, Any] | None, prefix: str) -> str:
    """Redact inline secrets/PII in text into reversible {{secret:...}} scratchpad refs."""
    if not text:
        return text
    state = _effective_state(state)
    version_before = scratchpad(state).get("_version", 0) if state is not None else 0
    if state is not None:
        text = str(redact_known_secrets(text, state))

    # Fast path: none of Bearer/URL/inline-kv/JWT/email/phone regexes can match
    # without at least one of these characters/substrings.
    if (
        "@" not in text
        and ":" not in text
        and "=" not in text
        and "+" not in text
        and "eyJ" not in text
        and " " not in text
    ):
        return text

    protected_refs: dict[str, str] = {}

    def _protect(ref: str) -> str:
        marker = f"\x00SEC_REF_{len(protected_refs)}\x00"
        protected_refs[marker] = ref
        return marker

    text = _SECRET_REF.sub(lambda m: _protect(m.group()), text)

    def _bearer_ref(match: re.Match) -> str:
        raw = match.group()
        if "\x00SEC_REF_" in raw:
            return raw
        token_val = raw.split(None, 1)[1] if " " in raw else raw
        if _is_non_secret_schema_or_placeholder(token_val):
            return raw
        ref = (
            store_secret(state, f"{prefix}.bearer", token_val)
            if state is not None
            else _UNAVAILABLE_REF
        )
        return f"Bearer {_protect(ref)}"

    text = _BEARER_RE.sub(_bearer_ref, text)

    def _url_ref(match: re.Match) -> str:
        raw = match.group()
        trimmed = raw.rstrip(".,;:)]}")
        redacted_url = _redact_url_secrets_in_text(trimmed, state, prefix)
        redacted_url = _SECRET_REF.sub(lambda m: _protect(m.group()), redacted_url)
        return redacted_url + raw[len(trimmed) :]

    text = _URL_RE.sub(_url_ref, text)

    def _inline_ref(match: re.Match) -> str:
        val = match.group(2)
        if (
            "\x00SEC_REF_" in val
            or _is_non_secret_schema_or_placeholder(val)
            or val.strip().lower() in _AUTH_SCHEME_WORDS
        ):
            return match.group(0)
        key_match = re.search(r"[A-Za-z0-9_-]+", match.group(1))
        key = key_match.group().lower() if key_match else "value"
        if _NON_SECRET_FIELD.match(key):
            return match.group(0)
        ref = (
            store_secret(state, f"{prefix}.{key}", val)
            if state is not None
            else _UNAVAILABLE_REF
        )
        return f"{match.group(1)}{_protect(ref)}"

    text = _INLINE_SECRET_RE.sub(_inline_ref, text)

    def _jwt_ref(match: re.Match) -> str:
        raw = match.group()
        ref = (
            store_secret(state, f"{prefix}.jwt", raw)
            if state is not None
            else _UNAVAILABLE_REF
        )
        return _protect(ref)

    text = _JWT_RE.sub(_jwt_ref, text)

    def _email_ref(match: re.Match) -> str:
        raw = match.group()
        ref = (
            store_secret(state, f"{prefix}.email", raw)
            if state is not None
            else _UNAVAILABLE_REF
        )
        return _protect(ref)

    text = _EMAIL_RE.sub(_email_ref, text)

    def _phone_ref(match: re.Match) -> str:
        raw = match.group()
        ref = (
            store_secret(state, f"{prefix}.phone", raw)
            if state is not None
            else _UNAVAILABLE_REF
        )
        return _protect(ref)

    text = _PHONE_RE.sub(_phone_ref, text)

    for marker, ref in protected_refs.items():
        text = text.replace(marker, ref)
    if state is not None and scratchpad(state).get("_version", 0) != version_before:
        text = str(redact_known_secrets(text, state))
    return text


def _is_sensitive_field_name(name: str) -> bool:
    return bool(_SECRET_FIELD.search(name)) and not bool(_NON_SECRET_FIELD.match(name))


def _is_redactable_scalar(item: Any) -> bool:
    if isinstance(item, bool) or not isinstance(item, (str, int, float)):
        return False
    if isinstance(item, (int, float)) and len(str(item)) < 6:
        return False
    if isinstance(item, str) and (
        _SECRET_REF.fullmatch(item.strip())
        or _is_non_secret_schema_or_placeholder(item)
    ):
        return False
    return True


def _is_redactable_secret(name: str, item: Any) -> bool:
    if not (_is_sensitive_field_name(name) and _is_redactable_scalar(item)):
        return False
    if name.lower() == "state" and isinstance(item, str):
        if item.strip().lower() in _NON_SECRET_STATE_VALUES:
            return False
    return True


def redact_sensitive_tree(value: Any, state: dict[str, Any], prefix: str) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = str(key)
            if _is_redactable_secret(name, item):
                result[name] = store_secret(state, f"{prefix}.{name}", item)
            elif _is_sensitive_field_name(name) and isinstance(item, list):
                result[name] = [
                    store_secret(state, f"{prefix}.{name}.{index}", elem)
                    if _is_redactable_scalar(elem)
                    else redact_sensitive_tree(elem, state, f"{prefix}.{name}.{index}")
                    for index, elem in enumerate(item)
                ]
            else:
                result[name] = redact_sensitive_tree(item, state, f"{prefix}.{name}")
        return result
    if isinstance(value, list):
        return [
            redact_sensitive_tree(item, state, f"{prefix}.{index}")
            for index, item in enumerate(value)
        ]
    if isinstance(value, str):
        if value.lstrip().startswith(("{", "[")):
            try:
                nested = json.loads(value)
            except json.JSONDecodeError:
                nested = None
            if isinstance(nested, (dict, list)):
                return json.dumps(
                    redact_sensitive_tree(nested, state, prefix),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
        return redact_text_secrets(value, state, prefix)
    return value


def redact_tool_payload(raw: str, state: dict[str, Any], prefix: str) -> str:
    """Reversibly tokenize sensitive fields/text in a tool output into {{secret:...}} refs."""
    if not raw:
        return raw
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            tokenized = redact_sensitive_tree(parsed, state, prefix)
            return json.dumps(tokenized, ensure_ascii=False)
    return redact_text_secrets(raw, state, prefix)


def scrub_output_secrets(
    text: str, state: dict[str, Any], prefix: str = "analysis"
) -> str:
    """Scrub raw secrets, partial JWT segments, and inline secrets from local script output."""
    if not text:
        return text
    cleaned = str(redact_known_secrets(text, state))
    values = scratchpad(state).get("values", {})
    # Also redact individual dot-separated JWT segments (>= 16 chars) of stored secrets
    # so a script cannot accidentally leak a sliced payload or signature.
    segment_replacements: list[tuple[str, str]] = []
    for key, secret in values.items():
        if not secret or "." not in secret:
            continue
        parts = secret.split(".")
        if len(parts) == 3 and all(len(part) >= 12 for part in parts):
            ref = f"{{{{secret:{key}}}}}"
            for part in parts:
                if len(part) >= 16:
                    segment_replacements.append((part, f"{ref}[segment]"))
    for seg, replacement in sorted(
        segment_replacements, key=lambda item: len(item[0]), reverse=True
    ):
        cleaned = cleaned.replace(seg, replacement)
    return redact_text_secrets(cleaned, state, prefix)


def _derive_clipboard_key(raw_key: str | None) -> bytes | None:
    secret_key = (
        raw_key if raw_key is not None else os.environ.get(_CLIPBOARD_KEY_ENV, "")
    ).strip()
    if not secret_key:
        return None
    return hashlib.sha256(secret_key.encode("utf-8")).digest()


def encrypt_clipboard(
    state: dict[str, Any], *, key: str | None = None, aad: str = ""
) -> str | None:
    """Encrypt the request secret clipboard for DB retention alongside an investigation.

    Uses AES-256-GCM keyed from SECRET_CLIPBOARD_KEY (or explicit `key`).
    Returns None when the clipboard is empty or no key is configured.
    """
    data = state.get(_STATE_KEY)
    curl_commands = state.get("_user_curl_commands")
    values = data.get("values", {}) if isinstance(data, dict) else {}
    user_urls = data.get("user_urls", set()) if isinstance(data, dict) else set()
    tombstones = (
        {
            str(k): dict(v)
            for k, v in (data.get("tombstones") or {}).items()
            if isinstance(k, str) and isinstance(v, dict)
        }
        if isinstance(data, dict)
        else {}
    )
    commands = (
        [str(cmd) for cmd in curl_commands if isinstance(cmd, str) and cmd.strip()]
        if isinstance(curl_commands, list)
        else []
    )
    if not values and not user_urls and not commands and not tombstones:
        return None
    derived_key = _derive_clipboard_key(key)
    if derived_key is None:
        logger.warning(
            "[secret_scratchpad] %s is not configured; skipping encrypted clipboard persistence",
            _CLIPBOARD_KEY_ENV,
        )
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError(
            "cryptography package is required for SECRET_CLIPBOARD_KEY encryption."
        ) from exc

    payload_dict: dict[str, Any] = {
        "version": 2,
        "values": {str(k): str(v) for k, v in values.items()},
        "user_urls": sorted(str(u) for u in user_urls),
        "curl_commands": commands,
    }
    if tombstones:
        payload_dict["tombstones"] = tombstones
    payload = json.dumps(
        payload_dict,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    nonce = os.urandom(12)
    aad_bytes = aad.encode("utf-8") if aad else None
    ciphertext = AESGCM(derived_key).encrypt(nonce, payload, aad_bytes)
    token = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return f"{_CLIPBOARD_BLOB_PREFIX}{token}"


def decrypt_clipboard(
    blob: str | None,
    state: dict[str, Any],
    *,
    key: str | None = None,
    aad: str = "",
) -> bool:
    """Decrypt a persisted clipboard blob and hydrate `state` without clobbering newer entries."""
    if not blob or not isinstance(blob, str):
        return False
    if not blob.startswith(_CLIPBOARD_BLOB_PREFIX):
        logger.warning("[secret_scratchpad] unsupported clipboard blob format")
        return False
    derived_key = _derive_clipboard_key(key)
    if derived_key is None:
        logger.warning(
            "[secret_scratchpad] %s is not configured; cannot decrypt retained clipboard",
            _CLIPBOARD_KEY_ENV,
        )
        return False
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise RuntimeError(
            "cryptography package is required for SECRET_CLIPBOARD_KEY decryption."
        ) from exc

    try:
        raw = base64.urlsafe_b64decode(
            blob[len(_CLIPBOARD_BLOB_PREFIX) :].encode("ascii")
        )
        if len(raw) <= 28:
            return False
        nonce, ciphertext = raw[:12], raw[12:]
        aad_bytes = aad.encode("utf-8") if aad else None
        plaintext = AESGCM(derived_key).decrypt(nonce, ciphertext, aad_bytes)
        parsed = json.loads(plaintext.decode("utf-8"))
    except Exception:  # noqa: BLE001 - treat key mismatch / corrupt blob as unavailable
        logger.warning("[secret_scratchpad] failed to decrypt retained clipboard blob")
        return False
    if not isinstance(parsed, dict):
        return False

    pad = scratchpad(state)
    pad_values = pad.setdefault("values", {})
    pad_tombstones = pad.setdefault("tombstones", {})
    stored_tombstones = parsed.get("tombstones")
    if isinstance(stored_tombstones, dict):
        for k, v in stored_tombstones.items():
            if (
                isinstance(k, str)
                and isinstance(v, dict)
                and k not in pad_values
                and k not in pad_tombstones
            ):
                pad_tombstones[k] = dict(v)
    stored_values = parsed.get("values")
    if isinstance(stored_values, dict):
        for k, v in stored_values.items():
            if (
                isinstance(k, str)
                and isinstance(v, str)
                and ".available_secret_keys." not in k
                and v.strip().lower() not in _NON_SECRET_LITERAL_VALUES
                and k not in pad_values
            ):
                pad_values[k] = v
                pad_tombstones.pop(k, None)
                pad["_version"] = pad.get("_version", 0) + 1
    stored_urls = parsed.get("user_urls")
    if isinstance(stored_urls, list):
        pad_urls = pad.setdefault("user_urls", set())
        for u in stored_urls:
            if isinstance(u, str) and u:
                pad_urls.add(u)
    stored_commands = parsed.get("curl_commands")
    if isinstance(stored_commands, list) and stored_commands:
        existing_commands = state.setdefault("_user_curl_commands", [])
        if isinstance(existing_commands, list):
            for cmd in stored_commands:
                if isinstance(cmd, str) and cmd and cmd not in existing_commands:
                    existing_commands.append(cmd)
            state["_user_supplied_curl_commands"] = existing_commands
    return True


def clear_scratchpad(state: dict[str, Any]) -> None:
    data = state.pop(_STATE_KEY, None)
    if isinstance(data, dict):
        values = data.get("values")
        if hasattr(values, "clear"):
            values.clear()
        urls = data.get("user_urls")
        if hasattr(urls, "clear"):
            urls.clear()
        tombstones = data.get("tombstones")
        if hasattr(tombstones, "clear"):
            tombstones.clear()
