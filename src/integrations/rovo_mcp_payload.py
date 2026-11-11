import json
import re
from typing import Any

_RESOURCE_LIST_KEYS = ("resources", "data", "result", "results")
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)


def extract_cloud_uuid(text: str, *, site: str) -> str | None:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        payload = None

    resources = payload if isinstance(payload, list) else []
    if isinstance(payload, dict):
        resources = [payload]
        for key in _RESOURCE_LIST_KEYS:
            if isinstance(payload.get(key), list):
                resources = payload[key]
                break

    valid = []
    for item in resources:
        if not isinstance(item, dict):
            continue
        cloud_id = str(item.get("id") or item.get("cloudId") or "")
        if _UUID_RE.fullmatch(cloud_id):
            valid.append((str(item.get("url") or item.get("siteUrl") or ""), cloud_id))
    fallback = _UUID_RE.search(text)
    return next(
        (cloud_id for url, cloud_id in valid if site in url),
        valid[0][1] if valid else fallback.group() if fallback else None,
    )


def extract_text(result: Any) -> str:
    if not result:
        return ""
    if isinstance(result, str):
        return result
    content = getattr(result, "content", result)
    items = content if isinstance(content, list) else [result]
    return "\n\n".join(text for item in items if (text := _content_text(item)))


def _content_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    text = getattr(item, "text", None)
    return text if isinstance(text, str) else str(item)
