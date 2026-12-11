"""Wait until the expected image commit is serving from a deployment."""

from __future__ import annotations

import argparse
import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


def wait_for_commit(
    base_url: str,
    expected_commit: str,
    *,
    attempts: int = 10,
    interval: int = 60,
) -> bool:
    url = f"{base_url.rstrip('/')}/version"
    for attempt in range(1, attempts + 1):
        time.sleep(interval)
        try:
            with urlopen(url, timeout=15) as response:
                payload = json.loads(response.read())
            deployed_commit = str(payload.get("commit", "")).strip().lower()
            if response.status == 200 and deployed_commit == expected_commit.lower():
                print(
                    f"Expected commit {expected_commit} is serving (check {attempt}/{attempts})."
                )
                return True
            detail = f"serving {deployed_commit or 'no commit value'}"
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
            detail = str(error)

        print(f"Deployment not updated yet: {detail} (check {attempt}/{attempts}).")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--attempts", type=int, default=15)
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    if args.attempts < 1 or args.interval < 0:
        parser.error("attempts must be positive and interval cannot be negative")

    if wait_for_commit(
        args.base_url,
        args.expected_commit,
        attempts=args.attempts,
        interval=args.interval,
    ):
        return 0
    print(
        f"Expected commit {args.expected_commit} did not reach preprod after {args.attempts} checks."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
