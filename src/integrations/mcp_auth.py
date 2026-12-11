"""Keep MCP login challenges verbatim in the originating investigation only."""

import json
import re
import threading
from urllib.parse import urlsplit

_AUTH = re.compile(
    r"authentication[_ -](?:required|failed|failure)|unauthori[sz]ed|unauthenticated|auth_required|"
    r"(?:login|log in|sign in) required|reauthenticat|(?:access )?token (?:has )?expired|invalid (?:credentials|api key)",
    re.I,
)
_CHALLENGE = re.compile(
    r"^(?:auth(?:entication)?[_ -](?:required|failed)|unauthori[sz]ed|unauthenticated|error:|mcp tool reported an error)",
    re.I,
)
_URL = re.compile(r"https?://[^\s<>\"'`]+", re.I)
_LOGIN_URL = re.compile(r"auth|login|sign.?in|oauth|connect|sso|session|flow=", re.I)
_KEY = "_mcp_authentication_required"


def _strings(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            yield value
        else:
            if isinstance(parsed, (dict, list)):
                yield from _strings(parsed)
            else:
                yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif hasattr(value, "model_dump"):
        yield from _strings(value.model_dump())


def _login_urls(messages):
    urls = []
    for message in messages:
        for match in _URL.finditer(message):
            url = match.group()
            # Remove only the Markdown wrapper, never the URL's # fragment.
            if (
                match.start()
                and message[match.start() - 1] == "("
                and url.endswith(")")
            ):
                url = url[:-1]
            if match.start() and message[match.start() - 1] == "<":
                url = url.split("|", 1)[0]
            try:
                parts = urlsplit(url)
                if (
                    parts.hostname
                    and parts.username is None
                    and parts.password is None
                    and _LOGIN_URL.search(
                        parts.hostname + parts.path + "?" + parts.query
                    )
                    and url not in urls
                ):
                    urls.append(url)
            except ValueError:
                continue
    return urls


def _declared_challenge(value):
    if isinstance(value, str):
        if _CHALLENGE.match(value.lstrip()):
            return True
        try:
            value = json.loads(value)
        except ValueError:
            return False
    if not isinstance(value, dict):
        return False
    return any(
        isinstance(value.get(key), str) and bool(_AUTH.search(value[key]))
        for key in ("error", "error_code", "code", "status")
    ) or _declared_challenge(value.get("error"))


def capture_authentication_failure(provider, result, *, state=None):
    """Capture raw MCP errors before wrappers/audit compaction can shorten them."""
    if isinstance(result, Exception):
        payload = [str(result), getattr(result, "error", None)]
        failed = True
    else:
        payload = [getattr(item, "text", "") for item in getattr(result, "content", [])]
        payload.append(getattr(result, "structuredContent", None))
        failed = bool(getattr(result, "isError", False)) or any(
            _declared_challenge(item) for item in payload
        )
    messages = list(_strings(payload))
    text = "\n".join(messages)
    if not failed or not _AUTH.search(text):
        return False
    if state is None:
        from src.llm.run_context import current_request_context

        context = current_request_context.get(None)
        if context is None:
            return True
        state = context.request_state
    urls = _login_urls(messages)
    lock = state.setdefault("_mcp_authentication_lock", threading.Lock())
    with lock:
        notes = state.setdefault(_KEY, {})
        existing = notes.setdefault(provider, [])
        existing.extend(url for url in urls if url not in existing)
    return True


def authentication_notes(state):
    return [
        {"provider": provider, "urls": list(urls)}
        for provider, urls in state.get(_KEY, {}).items()
    ]


def append_authentication_note(response, notes):
    if not notes:
        return response
    lines = [response.rstrip(), "", "**Special note — MCP authentication required**"]
    for note in notes:
        provider = note["provider"].replace("_", " ").title()
        if note["urls"]:
            lines.extend(
                f"- **{provider}**: [Authenticate {provider}](<{url}>)"
                for url in note["urls"]
            )
        else:
            lines.append(
                f"- **{provider}**: the MCP did not return a login URL. Reconnect this integration and retry."
            )
    return "\n".join(lines)
