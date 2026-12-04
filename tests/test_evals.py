import json
import unittest
from unittest.mock import patch

from evals.run import (
    _has_delivered_peer_direction,
    _has_in_progress_review,
    evaluate_case,
)


class GoldenQueryEvalTests(unittest.TestCase):
    def test_check_in_requires_a_direction_while_the_same_task_is_active(self):
        start = {"id": "deployment", "event": "planned_task_started"}
        end = {**start, "event": "planned_task_finished"}
        review = {
            **start,
            "event": "core_progress_review",
            "finding": "Canary finished",
            "proposed_next_check": "Trace the change",
            "direction": "Check the full rollout first",
        }
        self.assertTrue(_has_in_progress_review([start, review, end]))
        for trace in (
            [start, end, review],
            [start, {**review, "id": "another"}],
            [start, {**review, "direction": ""}],
        ):
            self.assertFalse(_has_in_progress_review(trace))

    def test_peer_steering_requires_delivery_of_the_latest_direction(self):
        start = {"id": "a", "event": "planned_task_started"}
        receiver = {**start, "id": "b"}
        steer = {
            "id": "b",
            "event": "core_steered_teammate",
            "from_task": "a",
            "finding_id": "f",
            "next_check": "recheck time",
        }
        delivery = {**steer, "event": "core_direction_delivered"}
        prefix = [start, receiver, steer]
        self.assertTrue(_has_delivered_peer_direction(prefix + [delivery]))
        for trace in (
            prefix,
            [start, receiver, delivery],
            prefix + [{**steer, "next_check": "new scope"}, delivery],
            prefix + [{**receiver, "event": "planned_task_finished"}, delivery],
        ):
            self.assertFalse(_has_delivered_peer_direction(trace))

    @patch("evals.run.urlopen")
    def test_expected_phrases_and_verification_are_reported(self, urlopen):
        class Response:
            def __init__(self, status, payload):
                self.status = status
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return json.dumps(self.payload).encode()

        urlopen.side_effect = [
            Response(202, {"query_id": "job-1", "status_url": "/query/jobs/job-1"}),
            Response(
                200,
                {
                    "status": "complete",
                    "result": {
                        "response": "Use /readyz for readiness; /healthz is liveness.",
                        "verifications": [{"is_correct": True}],
                    },
                },
            ),
        ]
        result = evaluate_case(
            "http://localhost:8080",
            {
                "id": "readiness",
                "question": "Which probe endpoint?",
                "expected_phrases": ["/readyz", "/healthz"],
            },
            timeout=5,
        )

        self.assertTrue(result["passed"])
        self.assertTrue(result["has_verification"])
        request = urlopen.call_args_list[0].args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/query/jobs")
        self.assertEqual(
            json.loads(request.data), {"question": "Which probe endpoint?"}
        )
        self.assertTrue(request.get_header("Idempotency-key"))
        self.assertEqual(
            urlopen.call_args_list[1].args[0].full_url,
            "http://localhost:8080/query/jobs/job-1?after=0",
        )

    @patch("evals.run.urlopen")
    def test_missing_expected_phrase_fails_case(self, urlopen):
        class Response:
            def __init__(self, status, payload):
                self.status = status
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return json.dumps(self.payload).encode()

        urlopen.side_effect = [
            Response(202, {"query_id": "job-1", "status_url": "/query/jobs/job-1"}),
            Response(
                200,
                {
                    "status": "complete",
                    "result": {"response": "Only /healthz is a liveness check."},
                },
            ),
        ]
        result = evaluate_case(
            "http://localhost:8080",
            {
                "id": "readiness",
                "question": "Which probe endpoint?",
                "expected_phrases": ["/readyz"],
                "expected_phrase_groups": [["06:44", "06:45"], ["live", "healthz"]],
            },
            timeout=5,
        )

        self.assertFalse(result["passed"])
        self.assertEqual(
            result["missing_expected_phrases"], ["/readyz", "06:44 or 06:45"]
        )


if __name__ == "__main__":
    unittest.main()
