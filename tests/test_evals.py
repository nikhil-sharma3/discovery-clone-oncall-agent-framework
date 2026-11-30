import json
import unittest
from unittest.mock import patch

from evals.run import evaluate_case


class GoldenQueryEvalTests(unittest.TestCase):
    @patch("evals.run.urlopen")
    def test_expected_phrases_and_verification_are_reported(self, urlopen):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return json.dumps(
                    {
                        "response": "Use /readyz for readiness; /healthz is liveness.",
                        "verifications": [{"is_correct": True}],
                    }
                ).encode()

        urlopen.return_value = Response()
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
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:8080/query")
        self.assertEqual(json.loads(request.data), {"question": "Which probe endpoint?"})

    @patch("evals.run.urlopen")
    def test_missing_expected_phrase_fails_case(self, urlopen):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"response":"Only /healthz is a liveness check."}'

        urlopen.return_value = Response()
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
