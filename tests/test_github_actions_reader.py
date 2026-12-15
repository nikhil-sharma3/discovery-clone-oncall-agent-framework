import json
import unittest
from types import SimpleNamespace
from typing import cast, get_args
from unittest.mock import Mock, patch

from pydantic import ValidationError

from src.agents.agent_context import AgentRole
from src.agents.agent_team import AGENT_ROLES, AgentTeam
from src.agents.investigation import create_investigation_tools
from src.agents.tools.github_actions_tools import create_github_actions_tools
from src.agents.tools.tool_def import ToolDef
from src.integrations.github_actions_read_client import GitHubActionsReadClient
from src.llm.run_context import AgentRunContext, current_request_context


def response(status=200, data=None, headers=None, chunks=None):
    return SimpleNamespace(
        status_code=status,
        headers=headers or {},
        close=Mock(),
        iter_content=lambda _size: iter(
            chunks if chunks is not None else [json.dumps(data).encode()]
        ),
    )


class ActionsReaderTests(unittest.TestCase):
    def setUp(self):
        self.client = GitHubActionsReadClient("fixture-read-token")

    def test_job_metadata_is_projected_and_uses_get_only(self):
        reply = response(
            data={
                "id": 3,
                "head_sha": "a" * 40,
                "conclusion": "failure",
                "unneeded_payload": "large",
                "steps": [
                    {"name": "Build", "conclusion": "failure", "unneeded": "extra"}
                ],
            }
        )
        with patch(
            "src.integrations.github_actions_read_client.requests.get",
            return_value=reply,
        ) as get:
            result = self.client.read("hs-core-widget-binder-query", "job", job_id=3)
        self.assertEqual(result["steps"], [{"name": "Build", "conclusion": "failure"}])
        self.assertNotIn("unneeded_payload", result)
        self.assertTrue(get.call_args.args[0].endswith("/actions/jobs/3"))
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        reply.close.assert_called_once()

    def test_redirect_never_forwards_pat_and_range_ignored_still_returns_bounded_tail(
        self,
    ):
        redirect = response(
            302,
            headers={
                "Location": "https://logs.blob.core.windows.net/container/log?sig=fixture"
            },
        )
        logs = response(
            chunks=[
                b"OLD-BEGINNING\n" + b"x" * 600000,
                b"\n##[error] compiler: undefined symbol\nprocess exited 1",
            ]
        )
        with patch(
            "src.integrations.github_actions_read_client.requests.get",
            side_effect=[redirect, logs],
        ) as get:
            result = self.client.read(
                "hs-core-widget-binder-query", "logs", job_id=3, run_id=2
            )
        self.assertIn("undefined symbol", result["content"])
        self.assertNotIn("OLD-BEGINNING", result["content"])
        self.assertLessEqual(len(result["content"]), 16000)
        self.assertNotIn("Authorization", get.call_args_list[1].kwargs["headers"])
        self.assertIn("Authorization", get.call_args_list[0].kwargs["headers"])
        self.assertFalse(result["transfer_limit_reached"])

    def test_untrusted_redirect_and_write_operations_fail_before_request(self):
        with patch(
            "src.integrations.github_actions_read_client.requests.get",
            return_value=response(
                302, headers={"Location": "https://untrusted.example/log"}
            ),
        ) as get:
            with self.assertRaisesRegex(ValueError, "unsupported log-download host"):
                self.client.read("hs-core-widget-binder-query", "logs", job_id=3)
            self.assertEqual(get.call_count, 1)
        with patch("src.integrations.github_actions_read_client.requests.get") as get:
            for operation in ("rerun", "cancel", "dispatch", "workflow_write"):
                with self.assertRaises(ValueError):
                    self.client.read("hs-core-widget-binder-query", operation, run_id=2)
            with self.assertRaises(ValueError):
                self.client.read("another-org/private-repo", "runs")
            get.assert_not_called()
        tool = create_github_actions_tools(self.client)[0]
        self.assertEqual(set(tool.agent_roles), set(get_args(AgentRole)))
        with self.assertRaises(ValidationError):
            tool.invoke({"repo": "hs-core-widget-binder-query", "operation": "rerun"})

    def test_explicit_zero_offset_reads_beginning_of_captured_window(self):
        with patch(
            "src.integrations.github_actions_read_client.requests.get",
            return_value=response(chunks=[b"first\nsecond\nthird"]),
        ):
            result = self.client.read(
                "hs-core-widget-binder-query", "logs", job_id=3, offset=0, limit=1
            )
        self.assertEqual(result["content"], "1: first")
        self.assertEqual(result["next_offset"], 1)

    def test_actions_schema_is_deferred_for_explicit_activation(self):
        team = AgentTeam.__new__(AgentTeam)
        tools = cast(list[ToolDef], [SimpleNamespace(name="github_actions_read")])
        team._direct_tool_defs = {role: tools for role in AGENT_ROLES}
        team._mcp_tool_defs = tools
        self.assertEqual(
            team.prepare_tool_selection("PAT has permission now")["deployment"], set()
        )

    def test_missing_capability_is_verified_without_fake_source_calls(self):
        context = AgentRunContext(
            request_state={"_available_tool_names": [], "agent_role": "deployment"}
        )
        token = current_request_context.set(context)
        self.addCleanup(current_request_context.reset, token)
        tool = create_investigation_tools()[0]
        args = {
            "question_type": "incident",
            "checks": [
                {
                    "id": "logs",
                    "question": "Read failed job logs",
                    "status": "blocked",
                    "finding": "Actions reader is not registered",
                    "missing_capability": "github_actions",
                }
            ],
        }
        self.assertNotIn("Error:", tool.invoke(args))
        context.request_state["_available_tool_names"] = ["github_actions_read"]
        res = tool.invoke(args)
        self.assertIn("github_actions_read", res)
        self.assertIn("kept open", res)
