import json
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.agents.query_result import QueryResult
from src.api.middleware import setup_middleware
from src.api.query_jobs import JobCapacityError, QueryJobs
from src.api.query_routes import register_query_routes
from src.api.types import AgentFlask


def wait_for(check):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.005)
    raise AssertionError("Background investigation did not reach the expected state")


class QueryJobRouteTests(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()
        self.entered = threading.Event()
        self.addCleanup(self.release.set)

        def investigate(question, **kwargs):
            kwargs["progress_callback"](
                {"type": "progress", "message": "Reading code", "stage": "tools"}
            )
            self.entered.set()
            self.release.wait(3)
            return QueryResult(
                {"response": "Answer", "token_usage": {"total_input_tokens": 12}}
            )

        self.agent = Mock(side_effect=investigate)
        self.app = AgentFlask(__name__)
        self.app.testing = True
        self.app.services = SimpleNamespace(
            agent=SimpleNamespace(process_query=self.agent),
            registry=SimpleNamespace(keys=lambda: []),
            audit_log=SimpleNamespace(enabled=False),
            rate_limiter=SimpleNamespace(
                record_tokens=Mock(
                    return_value={"tokens_used_this_hour": 12, "hourly_limit": 0}
                )
            ),
        )
        self.app.services.rate_limiter.can_accept_request = Mock(
            return_value=(True, {})
        )
        setup_middleware(self.app)
        register_query_routes(self.app)
        self.client = self.app.test_client()

    def test_version_endpoint_reports_baked_commit_sha(self):
        with patch.dict("os.environ", {"SERVICE_COMMIT_SHA": "deadbeef"}):
            response = self.client.get("/version")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"commit": "deadbeef"})

    def test_long_running_work_returns_accepted_and_polls_without_rerunning(self):
        body = {
            "question": "PP",
            "team": "identity",
            "agent_role": "deployment",
            "thread_history": [{"role": "user", "content": "Which image?"}],
        }
        key = str(uuid.uuid4())
        accepted = self.client.post(
            "/query/jobs", json=body, headers={"Idempotency-Key": key}
        )
        self.assertEqual(accepted.status_code, 202)
        self.assertTrue(self.entered.wait(1))
        url = accepted.headers["Location"]
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        first = self.client.get(url).get_json()
        self.assertEqual(first["status"], "running")
        self.assertEqual(first["events"][0]["message"], "Reading code")
        self.assertEqual(self.client.get(url + "?after=1").get_json()["events"], [])
        replay = self.client.post(
            "/query/jobs", json=body, headers={"Idempotency-Key": key}
        )
        self.assertEqual(replay.get_json()["query_id"], key)
        self.assertEqual(self.agent.call_count, 1)
        self.assertTrue(self.agent.call_args.args[0].endswith("PP"))
        self.assertIn("Which image?", self.agent.call_args.args[0])
        self.assertNotIn("agent_role", self.agent.call_args.kwargs)
        self.assertEqual(self.agent.call_args.kwargs["team"], "identity")
        self.release.set()
        completed = wait_for(
            lambda: (
                x
                if (x := self.client.get(url).get_json())["status"] == "complete"
                else None
            )
        )
        self.assertEqual(completed["result"]["response"], "Answer")
        self.assertEqual(completed["result"]["query_id"], key)
        self.assertEqual(completed["result"]["thread_context"]["previous_messages"], 1)
        self.client.get(url)
        self.app.services.rate_limiter.record_tokens.assert_called_once_with(12)

    def test_bad_inputs_and_conflicting_request_ids_never_create_extra_work(self):
        for body in [{}, {"question": "x", "thread_history": None}]:
            self.assertEqual(
                self.client.post("/query/jobs", json=body).status_code, 400
            )
        self.assertEqual(
            self.client.post(
                "/query/jobs",
                json={"question": "x"},
                headers={"Idempotency-Key": "bad"},
            ).status_code,
            400,
        )
        self.agent.assert_not_called()
        key = str(uuid.uuid4())
        self.client.post(
            "/query/jobs", json={"question": "x"}, headers={"Idempotency-Key": key}
        )
        self.assertTrue(self.entered.wait(1))
        self.assertEqual(
            self.client.post(
                "/query/jobs",
                json={"question": "different"},
                headers={"Idempotency-Key": key},
            ).status_code,
            409,
        )
        self.assertEqual(
            self.client.get(f"/query/jobs/{key}?after=-1").status_code, 400
        )
        self.assertEqual(
            self.client.get(f"/query/jobs/{key}?after=bad").status_code, 400
        )
        self.assertEqual(
            self.client.get(f"/query/jobs/{uuid.uuid4()}").status_code, 404
        )
        self.assertEqual(self.agent.call_count, 1)

    def test_failure_is_terminal_and_does_not_expose_exception(self):
        self.agent.side_effect = RuntimeError("private diagnostic")
        with self.assertLogs("src.api.query_routes", level="ERROR"):
            accepted = self.client.post("/query/jobs", json={"question": "x"})
            url = accepted.headers["Location"]
            data = wait_for(
                lambda: (
                    x
                    if (x := self.client.get(url).get_json())["status"] == "error"
                    else None
                )
            )
        self.assertNotIn("private diagnostic", json.dumps(data))
        self.assertIsNone(data["result"])
        self.assertEqual(self.agent.call_count, 1)

    def test_optional_token_limiter_checks_submission_but_not_polls(self):
        self.app.services.rate_limiter.can_accept_request.return_value = (
            False,
            {"tokens_used_this_hour": 100, "hourly_limit": 100},
        )
        self.assertEqual(
            self.client.post("/query/jobs", json={"question": "x"}).status_code, 429
        )
        self.assertEqual(
            self.client.get(f"/query/jobs/{uuid.uuid4()}").status_code, 404
        )
        self.app.services.rate_limiter.can_accept_request.assert_called_once()
        self.agent.assert_not_called()

    def test_provider_metadata_keeps_the_existing_stream_json_fallback(self):
        self.agent.side_effect = None
        self.agent.return_value = QueryResult(
            {"response": "ok", "metadata": SimpleNamespace(provider="test")}
        )
        accepted = self.client.post("/query/jobs", json={"question": "x"})
        url = accepted.headers["Location"]
        data = wait_for(
            lambda: (
                x
                if (x := self.client.get(url).get_json())["status"] == "complete"
                else None
            )
        )
        self.assertIn("provider", data["result"]["metadata"])


class QueryJobStoreTests(unittest.TestCase):
    def test_progress_and_completed_retention_are_bounded_and_running_jobs_are_not_expired(
        self,
    ):
        now = [0]
        store = QueryJobs(
            ttl_seconds=10, max_active=1, max_completed=1, clock=lambda: now[0]
        )
        release = threading.Event()
        published = threading.Event()
        self.addCleanup(release.set)

        def work(_id, publish):
            for i in range(300):
                publish({"type": "progress", "message": str(i), "stage": "checking"})
            published.set()
            release.wait(3)
            return {"response": "ok"}

        key = store.start(work)
        self.assertTrue(published.wait(1))
        with self.assertRaises(JobCapacityError):
            store.start(work)
        now[0] = 100
        snapshot = store.snapshot(key)
        self.assertEqual(snapshot["status"], "running")
        self.assertEqual(len(snapshot["events"]), 256)
        self.assertEqual(len(store.snapshot(key, 295)["events"]), 5)
        release.set()
        wait_for(lambda: store.snapshot(key)["status"] == "complete")
        second = store.start(lambda *_: {"response": "new"})
        wait_for(lambda: store.snapshot(second)["status"] == "complete")
        self.assertIsNone(store.snapshot(key))
        now[0] = 111
        self.assertIsNone(store.snapshot(second))
