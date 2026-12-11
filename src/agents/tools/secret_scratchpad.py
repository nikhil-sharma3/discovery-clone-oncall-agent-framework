"""Request-local secret storage for tool-to-tool use without model exposure."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote, quote_plus

_STATE_KEY = "_local_secret_scratchpad"
_SECRET_REF = re.compile(r"\{\{secret:([A-Za-z0-9_.-]+)(\|(url|path))?\}\}")
_MAX_SECRET_VALUES = 256
_MAX_SECRET_VALUE_CHARS = 16_384
_MAX_SECRET_TOTAL_CHARS = 256_000
_UNAVAILABLE_REF = "{{secret:unavailable}}"
_SECRET_FIELD = re.compile(
    r"(?i)(token|password|passwd|secret|credential|authorization|cookie|"
    r"api[_-]?key|signature|\bsig\b|jwt|session|state|code_verifier|"
    r"client_secret|private_key|x-bf-vk)"
)


def encode_secret_reference(reference: str, mode: str | None = None) -> str:
    """Add a local URL encoding hint without hand-building reference syntax."""
    match = _SECRET_REF.fullmatch(reference)
    if match is None or mode not in {"url", "path"}:
        return reference
    return f"{{{{secret:{match.group(1)}|{mode}}}}}"


def scratchpad(state: dict[str, Any]) -> dict[str, Any]:
    return state.setdefault(_STATE_KEY, {"values": {}, "user_urls": set()})


def store_secret(state: dict[str, Any], key: str, value: Any) -> str:
    if value is None or value == "":
        return ""
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:180]
    text = str(value)
    values = scratchpad(state)["values"]
    if len(text) > _MAX_SECRET_VALUE_CHARS:
        return _UNAVAILABLE_REF
    current_total = sum(len(item) for item in values.values())
    if key not in values and len(values) >= _MAX_SECRET_VALUES:
        return _UNAVAILABLE_REF
    new_total = current_total - len(values.get(key, "")) + len(text)
    if new_total > _MAX_SECRET_TOTAL_CHARS:
        return _UNAVAILABLE_REF
    values[key] = text
    return f"{{{{secret:{key}}}}}"


def resolve_secret_refs(value: Any, state: dict[str, Any]) -> Any:
    values = scratchpad(state).get("values", {})

    def resolve(text: str) -> str:
        def replace(match: re.Match) -> str:
            key = match.group(1)
            if key not in values:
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


def redact_known_secrets(value: Any, state: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {key: redact_known_secrets(item, state) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_known_secrets(item, state) for item in value]
    if not isinstance(value, str):
        return value
    values = scratchpad(state).get("values", {})
    protected_refs: dict[str, str] = {}

    def protect_reference(match: re.Match) -> str:
        marker = f"\x00SECRETREF{len(protected_refs)}\x00"
        protected_refs[marker] = match.group()
        return marker

    value = _SECRET_REF.sub(protect_reference, value)
    replacements = []
    for key, secret in values.items():
        if not secret:
            continue
        reference = f"{{{{secret:{key}}}}}"
        for variant in {secret, quote(secret, safe=""), quote_plus(secret, safe="")}:
            if variant:
                replacements.append((variant, reference))
    for secret, reference in sorted(
        replacements, key=lambda item: len(item[0]), reverse=True
    ):
        value = value.replace(secret, reference)
    for marker, reference in protected_refs.items():
        value = value.replace(marker, reference)
    return value


def redact_sensitive_tree(value: Any, state: dict[str, Any], prefix: str) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = str(key)
            if _SECRET_FIELD.search(name) and isinstance(item, (str, int, float)):
                result[name] = store_secret(state, f"{prefix}.{name}", item)
            else:
                result[name] = redact_sensitive_tree(item, state, f"{prefix}.{name}")
        return result
    if isinstance(value, list):
        return [
            redact_sensitive_tree(item, state, f"{prefix}.{index}")
            for index, item in enumerate(value)
        ]
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            nested = json.loads(value)
        except json.JSONDecodeError:
            return value
        if isinstance(nested, (dict, list)):
            return json.dumps(
                redact_sensitive_tree(nested, state, prefix),
                ensure_ascii=False,
                separators=(",", ":"),
            )
    return value


def clear_scratchpad(state: dict[str, Any]) -> None:
    data = state.pop(_STATE_KEY, None)
    if isinstance(data, dict):
        values = data.get("values")
        if hasattr(values, "clear"):
            values.clear()
        urls = data.get("user_urls")
        if hasattr(urls, "clear"):
            urls.clear()
