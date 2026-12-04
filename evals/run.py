"""Run the golden query set against a CORE /query endpoint."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import uuid
from itertools import combinations
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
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


def _missing_required_tool_calls(tool_calls: list, requirements: list) -> list:
    missing = []
    available_calls = list(enumerate(tool_calls))
    for requirement in requirements:
        name_prefix = tuple(
            requirement.get("name_prefixes") or [requirement.get("name_prefix", "")]
        )
        input_contains = [
            value
            for value in [requirement.get("input_contains", "")]
            + requirement.get("input_contains_all", [])
            if value
        ]
        matching_calls = [
            (index, call)
            for index, call in available_calls
            if isinstance(call, dict)
            and call.get("success", True)
            and str(call.get("tool", "")).startswith(name_prefix)
            and all(
                str(value).casefold()
                in json.dumps(call.get("input", ""), ensure_ascii=False).casefold()
                for value in input_contains
            )
        ]
        if not matching_calls:
            missing.append(requirement)
        else:
            matched_index, _ = matching_calls[0]
            available_calls = [
                (index, call)
                for index, call in available_calls
                if index != matched_index
            ]
    return missing


def _required_tool_call_group_found(tool_calls: list, requirement: dict) -> bool:
    name_prefix = str(requirement.get("name_prefix", ""))
    count = int(requirement.get("count", 1))
    same_fields = requirement.get("same_input_fields", [])
    distinct_fields = requirement.get("distinct_input_fields", [])
    matching_inputs = []
    for call in tool_calls:
        if (
            not isinstance(call, dict)
            or not call.get("success", True)
            or not str(call.get("tool", "")).startswith(name_prefix)
        ):
            continue
        tool_input = call.get("input", {})
        if isinstance(tool_input, str):
            try:
                tool_input = json.loads(tool_input)
            except json.JSONDecodeError:
                continue
        if isinstance(tool_input, dict):
            matching_inputs.append(tool_input)
    for group in combinations(matching_inputs, count):
        if any(
            not group[0].get(field)
            or any(item.get(field) != group[0].get(field) for item in group[1:])
            for field in same_fields
        ):
            continue
        if any(
            len({item.get(field) for item in group if item.get(field)}) != count
            for field in distinct_fields
        ):
            continue
        return True
    return False


def _missing_required_tool_call_groups(tool_calls: list, requirements: list) -> list:
    return [
        requirement
        for requirement in requirements
        if not _required_tool_call_group_found(tool_calls, requirement)
    ]


def _has_in_progress_review(trace: list) -> bool:
    active = set()
    for step in trace:
        task = step.get("id")
        if not task:
            continue
        event = step.get("event")
        if event == "planned_task_started":
            active.add(task)
        elif event == "planned_task_finished":
            active.discard(task)
        elif event == "core_progress_review" and task in active:
            if all(
                str(step.get(key) or "").strip()
                for key in ("finding", "proposed_next_check", "direction")
            ):
                return True
    return False


def _has_delivered_peer_direction(trace: list) -> bool:
    pending = {}
    active = set()
    for step in trace:
        task = step.get("id")
        event = step.get("event")
        if event == "planned_task_started":
            active.add(task)
        elif event == "planned_task_finished":
            active.discard(task)
            pending.pop(task, None)
        elif (
            event == "core_steered_teammate"
            and step.get("from_task") in active
            and step["from_task"] != task
        ):
            pending[task] = (step.get("finding_id"), step.get("next_check"))
        elif event == "core_direction_delivered" and task in active:
            direction = (step.get("finding_id"), step.get("next_check"))
            if all(direction) and pending.get(task) == direction:
                return True
    return False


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
    missing.extend(
        " or ".join(options)
        for options in case.get("expected_phrase_groups", [])
        if not any(option.casefold() in folded for option in options)
    )
    missing_patterns = [
        rule["description"]
        for rule in case.get("required_answer_patterns", [])
        if not re.search(rule["pattern"], answer, re.IGNORECASE)
    ]
    present_forbidden = [
        phrase
        for phrase in case.get("forbidden_phrases", [])
        if phrase.casefold() in folded
    ]
    tool_calls = payload.get("tool_calls", [])
    if not isinstance(tool_calls, list):
        tool_calls = []
    missing_tool_calls = _missing_required_tool_calls(
        tool_calls, case.get("required_tool_calls", [])
    )
    missing_tool_call_groups = _missing_required_tool_call_groups(
        tool_calls, case.get("required_tool_call_groups", [])
    )
    missing_review = bool(
        case.get("require_progress_review")
    ) and not _has_in_progress_review(payload.get("trace") or [])
    missing_steering = bool(
        case.get("require_peer_steering")
    ) and not _has_delivered_peer_direction(payload.get("trace") or [])
    return {
        "id": case["id"],
        "passed": (
            not missing_steering
            and not missing_review
            and not payload.get("error")
            and bool(answer)
            and not missing
            and not missing_patterns
            and not present_forbidden
            and not missing_tool_calls
            and not missing_tool_call_groups
        ),
        "missing_peer_steering": missing_steering,
        "missing_progress_review": missing_review,
        "missing_expected_phrases": missing,
        "missing_answer_patterns": missing_patterns,
        "forbidden_phrases_present": present_forbidden,
        "missing_required_tool_calls": missing_tool_calls,
        "missing_required_tool_call_groups": missing_tool_call_groups,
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
