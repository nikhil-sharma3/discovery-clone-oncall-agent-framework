import json


def fmt(data: dict | list, max_chars: int = 2000) -> str:
    """Compact JSON-like string for injecting API response data into tool messages."""
    text = json.dumps(data, default=str, ensure_ascii=False)
    if len(text) > max_chars:
        text = text[:max_chars] + " ... (truncated)"
    return text
