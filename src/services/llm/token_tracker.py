"""
Token tracker for LLM calls across the application.

Tracks token usage from all LLM calls and provides aggregated totals per request.
The per-request shape mirrors the SDK's ``raw_usage`` response so callers can
read the canonical token breakdown without our app duplicating it.
"""

import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any, Optional

from src.settings import setting

_token_tracker_ctx: ContextVar[Optional["TokenTracker"]] = ContextVar(
    "token_tracker", default=None
)
_MAX_AUDIT_CAPTURE_CHARS = 8_192


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dict):
        normalized = {}
        for key, item in value.items():
            if (
                key in {"image_url", "file_data"}
                and isinstance(item, str)
                and item.startswith("data:")
            ):
                header, separator, data = item.partition(",")
                normalized[str(key)] = (
                    f"[binary data omitted from audit: {header.removeprefix('data:')}, "
                    f"{len(data)} base64 characters]"
                    if separator
                    else "[image data omitted from audit]"
                )
            else:
                normalized[str(key)] = _jsonable(item)
        return normalized
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _jsonable(model_dump(mode="json"))
        except Exception:
            pass
    return str(value)


def capture_debug_value(value: Any, limit: int = _MAX_AUDIT_CAPTURE_CHARS) -> Any:
    if value is None:
        return None
    normalized = _jsonable(value)
    serialized = json.dumps(normalized, ensure_ascii=False, default=str)
    if len(serialized) <= limit:
        return normalized
    captured = {
        "truncated": True,
        "original_chars": len(serialized),
        "excerpt": serialized[: max(0, limit - 128)],
    }
    # JSON escapes inside the excerpt can otherwise exceed the intended budget.
    while len(json.dumps(captured, ensure_ascii=False)) > limit and captured["excerpt"]:
        captured["excerpt"] = captured["excerpt"][: len(captured["excerpt"]) // 2]
    return captured


def _cache_write_tokens(raw_usage: dict[str, Any] | None) -> int:
    if not raw_usage:
        return 0
    details = raw_usage.get("input_tokens_details") or {}
    return int(details.get("cache_write_tokens") or 0)


def _cache_read_tokens(raw_usage: dict[str, Any] | None) -> int:
    if not raw_usage:
        return 0
    details = raw_usage.get("input_tokens_details") or {}
    return int(details.get("cached_tokens") or 0)


def _input_tokens(raw_usage: dict[str, Any] | None) -> int:
    return int((raw_usage or {}).get("input_tokens") or 0)


def _output_tokens(raw_usage: dict[str, Any] | None) -> int:
    return int((raw_usage or {}).get("output_tokens") or 0)


class TokenTracker:
    """Request-scoped token tracker for LLM calls."""

    def __init__(self):
        self.llm_requests: list[dict[str, Any]] = []
        mode = setting("AUDIT_CAPTURE_MODE", "compact").lower()
        self.capture_mode = mode if mode in {"compact", "full", "off"} else "compact"
        try:
            self.capture_limit = max(
                4096, min(1_048_576, int(setting("AUDIT_MAX_CAPTURE_CHARS", "65536")))
            )
        except ValueError:
            self.capture_limit = 65_536
        self.capture_used = 0
        self.capture_shortened = False
        self._prompts: dict[str, str] = {}
        self._catalogs: dict[str, str] = {}

    def capture(self, value: Any) -> Any:
        if value is None or self.capture_mode == "off":
            return None
        remaining = self.capture_limit - self.capture_used
        if remaining < 128:
            self.capture_shortened = True
            return None
        captured = capture_debug_value(
            value, min(remaining, 32768 if self.capture_mode == "full" else 8192)
        )
        self.capture_used += len(json.dumps(captured, ensure_ascii=False, default=str))
        self.capture_shortened |= (
            isinstance(captured, dict) and captured.get("truncated") is True
        )
        return captured

    def _once(
        self, value: Any, catalog: dict[str, str], prefix: str
    ) -> tuple[str | None, Any]:
        if value is None or self.capture_mode == "off":
            return None, None
        serialized = (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, default=str)
        )
        key = hashlib.sha256(serialized.encode()).hexdigest()
        if key in catalog:
            return catalog[key], None
        ref = f"{prefix}-{len(catalog) + 1}"
        catalog[key] = ref
        return ref, self.capture(value)

    def track_request(
        self,
        *,
        model: str,
        service: str,
        raw_usage: dict[str, Any] | None,
        response_id: str | None = None,
        tools_called: list[str] | None = None,
        response_text: str | None = None,
        system_prompt: str | None = None,
        input_items: Any = None,
        tools_available: Any = None,
        input_items_mode: str | None = None,
        status: str = "completed",
        error: str | None = None,
    ) -> None:
        prompt_ref, prompt = self._once(system_prompt, self._prompts, "prompt")
        tools_ref, tools = self._once(tools_available, self._catalogs, "tools")
        self.llm_requests.append(
            {
                "service": service,
                "model": model,
                "response_id": response_id,
                "raw_usage": raw_usage,
                "tools_called": list(tools_called or []),
                "response_text": self.capture(response_text or ""),
                "system_prompt": prompt,
                "system_prompt_ref": prompt_ref,
                "input_items": self.capture(input_items),
                "input_items_mode": input_items_mode,
                "tools_available": tools,
                "tools_available_ref": tools_ref,
                "status": status,
                "error": capture_debug_value(error, 512),
            }
        )

    def get_totals(self) -> dict[str, Any]:
        requests = list(self.llm_requests)
        return {
            "total_input_tokens": sum(_input_tokens(r["raw_usage"]) for r in requests),
            "total_output_tokens": sum(
                _output_tokens(r["raw_usage"]) for r in requests
            ),
            "total_cache_creation_input_tokens": sum(
                _cache_write_tokens(r["raw_usage"]) for r in requests
            ),
            "total_cache_read_input_tokens": sum(
                _cache_read_tokens(r["raw_usage"]) for r in requests
            ),
            "llm_requests": requests,
        }


def get_token_tracker() -> Optional[TokenTracker]:
    return _token_tracker_ctx.get()


def bind_token_tracker() -> tuple[TokenTracker, Token]:
    """Bind a fresh tracker and return the token needed to restore the context."""
    tracker = TokenTracker()
    token = _token_tracker_ctx.set(tracker)
    return tracker, token


def reset_token_tracker(token: Token) -> None:
    """Restore the tracker binding that preceded ``bind_token_tracker``."""
    _token_tracker_ctx.reset(token)


def create_token_tracker() -> TokenTracker:
    """Bind and return a fresh tracker for contexts that own their lifecycle."""
    tracker, _token = bind_token_tracker()
    return tracker


@contextmanager
def token_tracker_scope() -> Iterator[TokenTracker]:
    """Ensure one tracker is bound, resetting it only when this scope created it."""
    existing = get_token_tracker()
    if existing is not None:
        yield existing
        return

    tracker, token = bind_token_tracker()
    try:
        yield tracker
    finally:
        reset_token_tracker(token)
