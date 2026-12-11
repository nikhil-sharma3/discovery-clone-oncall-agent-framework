"""Fixed-origin, GET-only LaunchDarkly management API client."""

from __future__ import annotations

import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from src.settings import setting

_BASE_URL = "https://app.launchdarkly.com/api/v2"
_MAX_BYTES = 8 * 1024 * 1024


def resource_key(key: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", key) or key in {".", ".."}:
        raise ValueError("Use an exact LaunchDarkly resource key, not a URL or path.")
    return key


@dataclass(frozen=True)
class LaunchDarklyRead:
    data: dict
    fetched_at: str
    url: str


class ReadOnlyLaunchDarklyClient:
    """No generic HTTP method, body, arbitrary host or write endpoint is exposed."""

    def __init__(self, token: str, *, cache_seconds: int = 60):
        self._token = token
        self._cache_seconds = cache_seconds
        self._cache: OrderedDict[str, tuple[float, LaunchDarklyRead]] = OrderedDict()
        self._lock = threading.Lock()

    def _get(self, path: str, params: dict | None = None) -> LaunchDarklyRead:  # noqa: C901
        if not self._token:
            raise ValueError("LAUNCHDARKLY_SERVICE_TOKEN is not configured.")
        cache_key = path + json.dumps(params or {}, sort_keys=True)
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and time.monotonic() - cached[0] < self._cache_seconds:
                self._cache.move_to_end(cache_key)
                return cached[1]
        try:
            with requests.get(
                _BASE_URL + path,
                headers={"Authorization": self._token, "LD-API-Version": "20240415"},
                params=params or {},
                timeout=(5, 20),
                allow_redirects=False,
                stream=True,
                verify=setting("REQUESTS_CA_BUNDLE") or True,
            ) as response:
                status = response.status_code
                if status != 200:
                    reasons = {
                        401: "invalid or expired service token",
                        403: "token lacks permission for this resource",
                        404: "resource key not found or inaccessible",
                        429: "rate limited; retry later",
                    }
                    raise ValueError(
                        f"LaunchDarkly HTTP {status}: {reasons.get(status, 'read failed')}. Do not repeat unchanged requests."
                    )
                body = bytearray()
                for chunk in response.iter_content(chunk_size=65536):
                    body.extend(chunk)
                    if len(body) > _MAX_BYTES:
                        raise ValueError(
                            "LaunchDarkly response too large; narrow environment or listing page."
                        )
        except requests.exceptions.SSLError:
            raise ValueError(
                "LaunchDarkly TLS certificate verification failed; configure trusted REQUESTS_CA_BUNDLE."
            ) from None
        except requests.RequestException:
            raise ValueError("LaunchDarkly network request failed.") from None
        except OSError:
            raise ValueError(
                "LaunchDarkly trusted CA bundle could not be read."
            ) from None
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise ValueError(
                "LaunchDarkly returned an invalid JSON resource."
            ) from None
        result = LaunchDarklyRead(
            data, datetime.now(timezone.utc).isoformat(), _BASE_URL + path
        )
        with self._lock:
            self._cache[cache_key] = (time.monotonic(), result)
            self._cache.move_to_end(cache_key)
            while len(self._cache) > 128:
                self._cache.popitem(last=False)
        return result

    @staticmethod
    def _page(limit: int, offset: int) -> dict:
        if not 1 <= limit <= 50 or offset < 0:
            raise ValueError("Use limit 1–50 and a nonnegative offset.")
        return {"limit": limit, "offset": offset}

    def list_projects(self, limit: int = 20, offset: int = 0) -> LaunchDarklyRead:
        return self._get("/projects", self._page(limit, offset))

    def list_environments(
        self, project: str, limit: int = 20, offset: int = 0
    ) -> LaunchDarklyRead:
        return self._get(
            f"/projects/{resource_key(project)}/environments", self._page(limit, offset)
        )

    def list_flags(
        self,
        project: str,
        query: str = "",
        environment: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> LaunchDarklyRead:
        params = {**self._page(limit, offset), "summary": "true"}
        if query:
            if len(query) > 200 or any(c in query for c in ",:\r\n"):
                raise ValueError(
                    "Use a short literal flag name/key search without filter separators."
                )
            params["filter"] = "query:" + query
        if environment:
            params["env"] = resource_key(environment)
        return self._get(f"/flags/{resource_key(project)}", params)

    def get_flag(
        self, project: str, flag_key: str, environment: str
    ) -> LaunchDarklyRead:
        return self._get(
            f"/flags/{resource_key(project)}/{resource_key(flag_key)}",
            {"env": resource_key(environment)},
        )

    def get_segment(
        self, project: str, environment: str, segment_key: str
    ) -> LaunchDarklyRead:
        return self._get(
            f"/segments/{resource_key(project)}/{resource_key(environment)}/{resource_key(segment_key)}"
        )
