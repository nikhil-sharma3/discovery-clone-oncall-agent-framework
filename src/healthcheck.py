"""Container liveness probe; no model, MCP or database initialization."""

import json
import sys
from urllib.error import URLError
from urllib.request import urlopen

from src.settings import setting


def main() -> int:
    try:
        port = int(setting("API_PORT", "8080"))
        if not 1 <= port <= 65535:
            return 1
        with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
            return (
                0
                if response.status == 200 and json.load(response).get("status") == "ok"
                else 1
            )
    except (URLError, OSError, ValueError, TypeError, AttributeError):
        return 1


if __name__ == "__main__":
    sys.exit(main())
