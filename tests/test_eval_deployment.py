import json
import unittest
from unittest.mock import patch

from evals.wait_for_deployment import wait_for_commit


class DeploymentCommitPollTests(unittest.TestCase):
    @patch("evals.wait_for_deployment.time.sleep")
    @patch("evals.wait_for_deployment.urlopen")
    def test_polls_until_expected_commit_is_serving(self, urlopen, sleep):
        class Response:
            status = 200

            def __init__(self, commit):
                self.commit = commit

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return json.dumps({"commit": self.commit}).encode()

        urlopen.side_effect = [Response("old"), Response("ABC123")]
        self.assertTrue(
            wait_for_commit(
                "https://service.example/",
                "abc123",
                attempts=10,
                interval=60,
            )
        )
        self.assertEqual(urlopen.call_count, 2)
        self.assertEqual(sleep.call_count, 2)
        sleep.assert_called_with(60)

    @patch("evals.wait_for_deployment.time.sleep")
    @patch("evals.wait_for_deployment.urlopen")
    def test_returns_false_after_maximum_checks(self, urlopen, sleep):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                return b'{"commit":"old"}'

        urlopen.return_value = Response()
        self.assertFalse(
            wait_for_commit(
                "https://service.example",
                "new",
                attempts=3,
                interval=60,
            )
        )
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(sleep.call_count, 3)
