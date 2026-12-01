"""Run the golden query set against a CORE /query endpoint."""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urljoin
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


POLL_INTERVAL_SECONDS = 1
RETRYABLE_HTTP_STATUSES = {502, 503, 504}


def _request_json(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict | None = None,
    method: str = "GET",
    timeout: float,
) -> tuple[int, dict]:
    request = Request(url, data=data, headers=headers or {}, method=method)
    with urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
        return response.status, payload


def _submit_job(base_url: str, question: str, request_id: str, deadline: float) -> dict:
    url = f"{base_url.rstrip('/')}/query/jobs"
    data = json.dumps({"question": question}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Idempotency-Key": request_id}
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out submitting query job")
        try:
            status, payload = _request_json(
                url, data=data, headers=headers, method="POST", timeout=remaining
            )
            if status != 202:
                raise RuntimeError(f"Unexpected query job submission status: {status}")
            return payload
        except HTTPError as error:
            if error.code not in RETRYABLE_HTTP_STATUSES:
                raise
        except (URLError, TimeoutError):
            # The service may have accepted the job before a gateway/network error.
            # Reusing the idempotency key makes retrying the submission safe.
            pass
        time.sleep(min(POLL_INTERVAL_SECONDS, max(0, deadline - time.monotonic())))


def _poll_job(base_url: str, status_url: str, timeout: int) -> dict:
    deadline = time.monotonic() + timeout
    poll_url = urljoin(f"{base_url.rstrip('/')}/", status_url)
    cursor = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for query job")
        try:
            status, payload = _request_json(
                f"{poll_url}{'&' if '?' in poll_url else '?'}after={cursor}",
                timeout=min(remaining, 30),
            )
        except HTTPError as error:
            if error.code not in RETRYABLE_HTTP_STATUSES:
                raise
        except (URLError, TimeoutError):
            pass
        else:
            cursor = payload.get("next_cursor", cursor)
            if payload.get("status") == "complete":
                return payload.get("result") or {}
            if payload.get("status") == "error":
                raise RuntimeError(payload.get("error") or "Query job failed")
            if status != 200:
                raise RuntimeError(f"Unexpected query job poll status: {status}")
        time.sleep(min(POLL_INTERVAL_SECONDS, max(0, deadline - time.monotonic())))


def evaluate_case(base_url: str, case: dict, timeout: int) -> dict:
    started = time.monotonic()
    try:
        request_id = str(uuid.uuid4())
        accepted = _submit_job(
            base_url, case["question"], request_id, started + timeout
        )
        status_url = accepted.get("status_url")
        if not status_url:
            raise ValueError("Query job response did not include status_url")
        payload = _poll_job(
            base_url, status_url, max(1, int(started + timeout - time.monotonic()))
        )
    except (
        HTTPError,
        URLError,
        TimeoutError,
        json.JSONDecodeError,
        ValueError,
        RuntimeError,
    ) as error:
        return {"id": case["id"], "passed": False, "error": str(error)}

    answer = str(payload.get("response", ""))
    folded = answer.casefold()
    missing = [
        phrase
        for phrase in case.get("expected_phrases", [])
        if phrase.casefold() not in folded
    ]
    present_forbidden = [
        phrase
        for phrase in case.get("forbidden_phrases", [])
        if phrase.casefold() in folded
    ]
    return {
        "id": case["id"],
        "passed": bool(answer) and not missing and not present_forbidden,
        "missing_expected_phrases": missing,
        "forbidden_phrases_present": present_forbidden,
        "has_verification": bool(payload.get("verifications")),
        "latency_seconds": round(time.monotonic() - started, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url", required=True, help="Base URL for the running CORE service"
    )
    parser.add_argument(
        "--dataset", type=Path, default=Path(__file__).with_name("cases.jsonl")
    )
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()

    cases = [
        json.loads(line)
        for line in args.dataset.read_text().splitlines()
        if line.strip()
    ]
    if not cases:
        parser.error("dataset has no cases")

    results = [evaluate_case(args.base_url, case, args.timeout) for case in cases]
    passed = sum(result["passed"] for result in results)
    print(
        json.dumps(
            {"passed": passed, "total": len(results), "results": results}, indent=2
        )
    )
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
