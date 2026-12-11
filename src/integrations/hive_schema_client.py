"""Read-only Hive artifact downloads; credentials never enter agent arguments."""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from src.config import HiveCdnTarget

MAX_SCHEMA_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class HiveSchema:
    url: str
    text: str
    sha256: str
    fetched_at: str


class HiveSchemaClient:
    def __init__(
        self,
        targets: dict[str, HiveCdnTarget],
        cache_seconds: int = 300,
        ca_bundle: str = "",
    ):
        self._targets = targets
        self._cache_seconds = cache_seconds
        self._ca_bundle = ca_bundle
        self._cache: dict[str, tuple[float, HiveSchema]] = {}
        self._locks = {environment: threading.Lock() for environment in targets}

    def get(self, environment: str) -> HiveSchema:  # noqa: C901
        target = self._targets.get(environment)
        if target is None or not target.url or not target.token:
            raise ValueError(
                f"Hive CDN URL or token is not configured for {environment}."
            )
        url = urlsplit(target.url)
        if (
            url.scheme != "https"
            or url.netloc != "cdn.graphql-hive.com"
            or url.query
            or url.fragment
            or not re.fullmatch(r"/artifacts/v1/[0-9a-fA-F-]{36}/supergraph", url.path)
        ):
            raise ValueError(
                "Hive URL must be an HTTPS supergraph artifact on cdn.graphql-hive.com."
            )
        # Shared across roles: concurrent requests download a target only once.
        with self._locks[environment]:
            cached = self._cache.get(environment)
            if cached and time.monotonic() - cached[0] < self._cache_seconds:
                return cached[1]
            try:
                with requests.get(
                    target.url,
                    headers={"X-Hive-CDN-Key": target.token},
                    timeout=(5, 20),
                    allow_redirects=False,
                    stream=True,
                    verify=self._ca_bundle or True,
                ) as response:
                    if response.status_code != 200:
                        raise ValueError(
                            f"Hive CDN returned HTTP {response.status_code} for {environment}."
                        )
                    content = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        content.extend(chunk)
                        if len(content) > MAX_SCHEMA_BYTES:
                            raise ValueError(
                                "Hive schema exceeds the download size limit."
                            )
            except requests.exceptions.SSLError:
                raise ValueError(
                    f"Hive CDN TLS certificate verification failed for {environment}; "
                    "configure the trusted CA with REQUESTS_CA_BUNDLE."
                ) from None
            except requests.RequestException:
                # Exception representations can include request/header details.
                raise ValueError(
                    f"Hive CDN request failed for {environment}; check network access."
                ) from None
            except OSError:
                raise ValueError(
                    "Hive CDN CA bundle could not be read; check HIVE_CDN_CA_BUNDLE."
                ) from None
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("Hive CDN returned non-UTF-8 content.") from None
            if (
                not re.search(r"\benum\s+join__Graph\b", text)
                or "@join__graph" not in text
            ):
                raise ValueError(
                    "Hive CDN did not return a recognizable federation supergraph SDL."
                )
            schema = HiveSchema(
                url=target.url,
                text=text,
                sha256=hashlib.sha256(content).hexdigest(),
                fetched_at=datetime.now(timezone.utc).isoformat(),
            )
            self._cache[environment] = (time.monotonic(), schema)
            return schema
