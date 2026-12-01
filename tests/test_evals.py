import json
import unittest
from unittest.mock import patch

from evals.run import evaluate_case


class GoldenQueryEvalTests(unittest.TestCase):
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
            },
            timeout=5,
        )

        self.assertFalse(result["passed"])
        self.assertEqual(result["missing_expected_phrases"], ["/readyz"])


if __name__ == "__main__":
    unittest.main()
