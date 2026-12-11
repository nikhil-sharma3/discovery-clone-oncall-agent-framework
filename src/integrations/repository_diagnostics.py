"""Bounded credential-redacted repository failure details."""

import base64
import os
import re

from src.settings import is_secret


def repository_diagnostic(
    stderr: bytes | str, token: str = "", *, max_chars: int = 2000
) -> str:
    """Bound Git errors and remove credentials before they reach debug logs."""
    text = (
        stderr.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes)
        else str(stderr)
    )
    for name, value in os.environ.items():
        if value and is_secret(name):
            text = text.replace(value, "[redacted]")
    if token:
        for secret in (
            token,
            base64.b64encode(f"x-access-token:{token}".encode()).decode(),
            base64.b64encode(f"{token}:x-oauth-basic".encode()).decode(),
        ):
            text = text.replace(secret, "[redacted]")
    text = re.sub(
        r"(?im)^.*(?:authorization|cookie|x-bf-vk)\s*:.*$",
        "[credential header redacted]",
        text,
    )
    text = re.sub(r"(https?://)[^\s/@]+@", r"\1[redacted]@", text)
    text = re.sub(r"(https?://[^\s?#]+)[?#][^\s]*", r"\1?[redacted]", text)
    text = re.sub(
        r"(?i)([?&](?:sig|signature|access_token|token|key)=)[^\s&\"\')]+",
        r"\1[redacted]",
        text,
    )
    text = re.sub(
        r"github_pat_[A-Za-z0-9_]+|gh[pousr]_[A-Za-z0-9_]+", "[redacted]", text
    )
    text = re.sub(
        r"(?i)((?:password|token|secret|api[_-]?key)\s*[=:]\s*)\S+",
        r"\1[redacted]",
        text,
    )
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()
    return text[:max_chars] + (" [shortened]" if len(text) > max_chars else "")
