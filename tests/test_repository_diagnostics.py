import base64
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.agents.tools.repository_tools import create_repository_tools
from src.integrations.repository_cache import (
    RepositoryCache,
    RepositoryCacheError,
    _git_diagnostic,
)
from src.llm.run_context import AgentRunContext, current_request_context


class RepositoryDiagnosticTests(unittest.TestCase):
    def test_debug_failure_preserves_cause_and_redacts_credentials(self):
        token = "fixture-pat-not-a-real-credential"
        encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        stderr = (
            "fatal: unable to access 'https://user:password@github.com/hotstar/kube-grafana.git?token=hidden#fragment':\n"
            "SSL certificate problem: unable to get local issuer certificate\n"
            f"Authorization: Basic {encoded}\ncredential={token}\n"
        ).encode()
        with tempfile.TemporaryDirectory() as root:
            cache = RepositoryCache(root, token, read_only=False)
            with patch(
                "src.integrations.repository_cache.subprocess.run",
                return_value=subprocess.CompletedProcess([], 128, stderr=stderr),
            ):
                with self.assertLogs(
                    "src.integrations.repository_cache", level="DEBUG"
                ) as captured:
                    with self.assertRaises(RepositoryCacheError):
                        cache._run(
                            "kube-grafana",
                            "ls-remote",
                            "https://github.com/hotstar/kube-grafana.git",
                            network=True,
                        )
        logs = "\n".join(captured.output)
        self.assertIn("SSL certificate problem", logs)
        self.assertIn("repo=hotstar/kube-grafana operation=ls-remote exit=128", logs)
        for secret in (token, encoded, "user:password", "token=hidden", "#fragment"):
            self.assertNotIn(secret, logs)

    def test_diagnostics_are_bounded_and_do_not_contain_control_sequences(self):
        output = _git_diagnostic(b"fatal: HTTP 403\x00\x1b[31m\n" + b"x" * 3000, "")
        self.assertIn("HTTP 403", output)
        self.assertNotIn("\x00", output)
        self.assertNotIn("\x1b", output)
        self.assertLessEqual(len(output), 2012)

    def test_refresh_worker_logs_filesystem_failure_and_continues_next_cycle(self):
        with tempfile.TemporaryDirectory() as root:
            cache = RepositoryCache(root, read_only=False)
            cycles = []

            def finish_cycle(_seconds):
                cycles.append(True)
                if len(cycles) == 2:
                    cache._stop.set()

            with (
                patch(
                    "src.integrations.repository_cache.APPROVED_REPOSITORIES",
                    ("kube-grafana",),
                ),
                patch("src.integrations.repository_cache.threading.Thread") as thread,
                patch.object(
                    cache,
                    "refresh",
                    side_effect=[PermissionError("cache directory denied"), "a" * 40],
                ) as refresh,
                patch.object(
                    cache, "_commit", side_effect=RepositoryCacheError("not cached")
                ),
                patch.object(cache._stop, "wait", side_effect=finish_cycle),
                self.assertLogs(
                    "src.integrations.repository_cache", level="DEBUG"
                ) as captured,
            ):
                cache.start()
                thread.call_args.kwargs["target"]()
        self.assertEqual(refresh.call_count, 2)
        self.assertIn("cache directory denied", "\n".join(captured.output))


class RepositoryPipelineDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.context = AgentRunContext()
        self.token = current_request_context.set(self.context)
        self.addCleanup(current_request_context.reset, self.token)
        self.commit = "a" * 40

    def tools(self, cache=None, **providers):
        return {
            tool.name: tool
            for tool in create_repository_tools(
                [
                    SimpleNamespace(name=name, invoke=provider)
                    for name, provider in providers.items()
                ],
                cache,
            )
        }

    def read(self, tools):
        return tools["repository_read_files"].invoke(
            {"files": [{"repo": "um-token-validator", "path": "app/config.go"}]}
        )

    def test_cache_failure_and_successful_github_fallback_keep_the_pinned_revision(
        self,
    ):
        cache = SimpleNamespace(
            resolve=Mock(return_value=self.commit),
            read_file=Mock(side_effect=RepositoryCacheError("object missing")),
        )
        github = Mock(
            return_value="successfully downloaded text file (SHA: abc123)\nprivate-source-content"
        )
        tools = self.tools(cache, github_get_file_contents=github)
        with self.assertLogs(
            "src.agents.tools.repository_tools", level="DEBUG"
        ) as captured:
            result = self.read(tools)
        events = self.context.request_state["trace"]
        self.assertEqual(
            [event["stage"] for event in events],
            ["cache_read_failed", "github_file_fallback"],
        )
        self.assertEqual(events[0]["reason"], "object missing")
        self.assertEqual(github.call_args.args[0]["sha"], self.commit)
        self.assertIn("private-source-content", result)
        self.assertNotIn("private-source-content", "\n".join(captured.output))

    def test_provider_exception_reaches_sourcebot_instead_of_aborting_and_secrets_are_redacted(
        self,
    ):
        github = Mock(
            side_effect=RuntimeError("TLS failure fixture-private-virtual-key")
        )
        sourcebot = Mock(return_value="partial source evidence")
        tools = self.tools(
            github_get_file_contents=github, sourcebot_read_file=sourcebot
        )
        with patch.dict(
            "os.environ", {"BIFROST_GITHUB_MCP_API_KEY": "fixture-private-virtual-key"}
        ):
            with self.assertLogs(
                "src.agents.tools.repository_tools", level="DEBUG"
            ) as captured:
                result = self.read(tools)
        self.assertIn("partial source evidence", result)
        self.assertIn("TLS failure", result)
        self.assertNotIn(
            "fixture-private-virtual-key",
            result
            + "\n".join(captured.output)
            + str(self.context.request_state["trace"]),
        )
        sourcebot.assert_called_once()
        self.assertIn(
            "sourcebot_file_fallback",
            [event["stage"] for event in self.context.request_state["trace"]],
        )

    def test_pinned_search_failure_is_visible_without_searching_another_revision(self):
        cache = SimpleNamespace(
            resolve=Mock(return_value=self.commit),
            search=Mock(side_effect=RepositoryCacheError("corrupt object")),
        )
        github = Mock()
        tools = self.tools(cache, github_search_code=github)
        with self.assertLogs("src.agents.tools.repository_tools", level="DEBUG"):
            result = tools["repository_search"].invoke(
                {"repo": "um-token-validator", "query": "enricher"}
            )
        self.assertIn("pinned", result)
        self.assertEqual(
            self.context.request_state["trace"][0]["reason"], "corrupt object"
        )
        github.assert_not_called()

    def test_info_level_does_not_collect_debug_trace_events(self):
        github = Mock(return_value="Authentication required: sign in")
        sourcebot = Mock(return_value="Error: sourcebot unavailable")
        tools = self.tools(
            github_get_file_contents=github, sourcebot_read_file=sourcebot
        )
        with patch(
            "src.agents.tools.repository_tools.logger.isEnabledFor", return_value=False
        ):
            result = self.read(tools)
        self.assertIn("Authentication required", result)
        self.assertNotIn("trace", self.context.request_state)
