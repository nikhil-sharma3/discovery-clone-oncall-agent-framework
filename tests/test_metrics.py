import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.request import urlopen

from prometheus_client import REGISTRY

from src.agents.orchestrator_agent import OrchestratorAgent
from src.agents.query_result import QueryResult
from src.services import metrics
from src.services.llm.token_tracker import bind_token_tracker, reset_token_tracker


def sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0


class MetricsTests(unittest.TestCase):
    def test_query_counts_only_its_token_delta_and_rounds_once(self):
        tracker, token = bind_token_tracker()
        self.addCleanup(reset_token_tracker, token)
        tracker.track_request(
            model="before", service="test", raw_usage={"input_tokens": 100}
        )
        before = sample("oncall_agent_tokens_total", {"type": "input"})
        count = sample("oncall_agent_query_tokens_count", {"type": "input"})
        rounds = sample("oncall_agent_query_collaboration_rounds_sum")

        def investigate(*args, **kwargs):
            tracker.track_request(
                model="test",
                service="test",
                raw_usage={
                    "input_tokens": 17,
                    "output_tokens": 4,
                    "input_tokens_details": {"cached_tokens": 7},
                },
            )
            return QueryResult(
                {"collaboration": {"rounds_used": 3}, "response": "answer"}
            )

        agent = OrchestratorAgent.__new__(OrchestratorAgent)
        with patch.object(agent, "_process_query", side_effect=investigate):
            self.assertEqual(agent.process_query("test")["response"], "answer")
        self.assertEqual(
            sample("oncall_agent_tokens_total", {"type": "input"}) - before, 17
        )
        self.assertEqual(
            sample("oncall_agent_query_tokens_count", {"type": "input"}) - count, 1
        )
        self.assertEqual(
            sample("oncall_agent_query_collaboration_rounds_sum") - rounds, 3
        )
        self.assertEqual(sample("oncall_agent_queries_in_progress"), 0)

    def test_failure_preserves_consumed_tokens_and_resets_in_progress(self):
        tracker, token = bind_token_tracker()
        self.addCleanup(reset_token_tracker, token)
        before = sample("oncall_agent_queries_total", {"status": "error"})
        tokens = sample("oncall_agent_tokens_total", {"type": "input"})

        def fail(*args, **kwargs):
            tracker.track_request(
                model="test", service="test", raw_usage={"input_tokens": 11}
            )
            raise RuntimeError("routing failed")

        agent = OrchestratorAgent.__new__(OrchestratorAgent)
        with (
            patch.object(agent, "_process_query", side_effect=fail),
            self.assertRaises(RuntimeError),
        ):
            agent.process_query("test")
        self.assertEqual(
            sample("oncall_agent_queries_total", {"status": "error"}) - before, 1
        )
        self.assertEqual(
            sample("oncall_agent_tokens_total", {"type": "input"}) - tokens, 11
        )
        self.assertEqual(sample("oncall_agent_queries_in_progress"), 0)

    def test_only_counters_have_tool_names_and_outcomes_are_bounded(self):
        for i in range(100):
            metrics.track_tool_call(
                "dynamic-tool-" + str(i), "untrusted-status-" + str(i), 0.01
            )
            metrics.track_api_call("dynamic-api-" + str(i), "success", 0.01)
            metrics.track_db_call("dynamic-db-" + str(i), "success", 0.01)
        for family in REGISTRY.collect():
            if not family.name.startswith("oncall_agent_"):
                continue
            for point in family.samples:
                self.assertFalse(
                    {"tool", "repo", "query_id", "commit", "path", "db_key", "model"}
                    & point.labels.keys()
                )
                if "tool_name" in point.labels:
                    self.assertEqual(family.type, "counter")
                    self.assertIn(point.labels["status"], {"success", "error"})
                for key, value in point.labels.items():
                    if key != "tool_name":
                        self.assertFalse(
                            str(value).startswith(("dynamic-", "untrusted-"))
                        )

    def test_repository_clone_fetch_success_and_failure_are_separate(self):
        counts = {
            (op, status): sample(
                "oncall_agent_repository_cache_refresh_total",
                {"operation": op, "status": status},
            )
            for op in ["clone", "fetch"]
            for status in ["success", "error"]
        }
        with metrics.repository_refresh("clone"):
            pass
        with self.assertRaises(RuntimeError), metrics.repository_refresh("fetch"):
            raise RuntimeError("fetch failed")
        self.assertEqual(
            sample(
                "oncall_agent_repository_cache_refresh_total",
                {"operation": "clone", "status": "success"},
            )
            - counts["clone", "success"],
            1,
        )
        self.assertEqual(
            sample(
                "oncall_agent_repository_cache_refresh_total",
                {"operation": "fetch", "status": "error"},
            )
            - counts["fetch", "error"],
            1,
        )
        metrics.repository_counts(25, 28)
        self.assertEqual(
            sample("oncall_agent_repository_cache_repositories", {"state": "missing"}),
            3,
        )

    def test_dedicated_listener_serves_prometheus(self):
        server, thread = metrics.start_metrics_server(0, "127.0.0.1")
        try:
            with urlopen(
                f"http://127.0.0.1:{server.server_port}/metrics", timeout=3
            ) as response:
                body = response.read().decode()
                self.assertIn("oncall_agent_tokens_total", body)
                self.assertIn("oncall_agent_mcp_calls", body)
                self.assertIn("text/plain", response.headers["Content-Type"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class McpMetricsTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_call_is_counted_once_and_auth_errors_are_identified(self):
        session = SimpleNamespace(
            call_tool=AsyncMock(
                return_value=SimpleNamespace(
                    isError=True,
                    content=[
                        SimpleNamespace(text="Authentication required for harness")
                    ],
                )
            )
        )
        labels = {
            "provider": "harness",
            "tool_name": "arbitrary-tool-name",
            "status": "error",
        }
        before = sample("oncall_agent_mcp_calls_total", labels)
        errors = sample(
            "oncall_agent_mcp_errors_total",
            {"provider": "harness", "reason": "auth_required"},
        )
        await metrics.call_mcp(session, "arbitrary-tool-name", {}, provider="harness")
        metrics.track_tool_call("harness_arbitrary_tool_name", "failure", 0.1)
        self.assertEqual(sample("oncall_agent_mcp_calls_total", labels) - before, 1)
        self.assertEqual(
            sample(
                "oncall_agent_mcp_errors_total",
                {"provider": "harness", "reason": "auth_required"},
            )
            - errors,
            1,
        )
        session.call_tool.assert_awaited_once()

    async def test_timeout_and_exception_each_count_once(self):
        async def slow(**kwargs):
            await asyncio.sleep(5)

        session = SimpleNamespace(call_tool=slow)
        labels = {"provider": "github", "tool_name": "read-file", "status": "error"}
        before = sample("oncall_agent_mcp_calls_total", labels)
        errors = sample(
            "oncall_agent_mcp_errors_total", {"provider": "github", "reason": "timeout"}
        )
        with self.assertRaises(TimeoutError):
            await metrics.call_mcp(
                session, "read-file", {}, provider="github", timeout=0.001
            )
        self.assertEqual(sample("oncall_agent_mcp_calls_total", labels) - before, 1)
        self.assertEqual(
            sample(
                "oncall_agent_mcp_errors_total",
                {"provider": "github", "reason": "timeout"},
            )
            - errors,
            1,
        )
        session.call_tool = AsyncMock(side_effect=RuntimeError("network failed"))
        labels = {"provider": "github", "tool_name": "read-file", "status": "error"}
        before = sample("oncall_agent_mcp_calls_total", labels)
        with self.assertRaises(RuntimeError):
            await metrics.call_mcp(session, "read-file", {}, provider="github")
        self.assertEqual(sample("oncall_agent_mcp_calls_total", labels) - before, 1)
