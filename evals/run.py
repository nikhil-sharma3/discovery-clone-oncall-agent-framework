"""Run the golden query set against a CORE /query endpoint."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def evaluate_case(base_url: str, case: dict, timeout: int) -> dict:
    request = Request(
        f"{base_url.rstrip('/')}/query",
        data=json.dumps({"question": case["question"]}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    started = time.monotonic()
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
        return {"id": case["id"], "passed": False, "error": str(error)}

    answer = str(payload.get("response", ""))
    folded = answer.casefold()
    missing = [phrase for phrase in case.get("expected_phrases", []) if phrase.casefold() not in folded]
    present_forbidden = [phrase for phrase in case.get("forbidden_phrases", []) if phrase.casefold() in folded]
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
    parser.add_argument("--base-url", required=True, help="Base URL for the running CORE service")
    parser.add_argument("--dataset", type=Path, default=Path(__file__).with_name("cases.jsonl"))
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()

    cases = [json.loads(line) for line in args.dataset.read_text().splitlines() if line.strip()]
    if not cases:
        parser.error("dataset has no cases")

    results = [evaluate_case(args.base_url, case, args.timeout) for case in cases]
    passed = sum(result["passed"] for result in results)
    print(json.dumps({"passed": passed, "total": len(results), "results": results}, indent=2))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
