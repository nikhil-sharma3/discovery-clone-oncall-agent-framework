import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agents.exceptions import MaxTurnsExceeded

from src.agents.agent_context import AgentContext
from src.agents.collaboration import shared_evidence
from src.agents.response_formatter import ResponseFormatter
from src.agents.service_agent import ServiceAgent
from src.agents.tool_selection import select_mcp_tool_names
from src.agents.verification_agent import VerificationAgent
from src.agents.verification_runtime import format_evidence, parse_verdict
from src.integrations.read_only_mcp_client import _validate_scope
from src.llm.run_context import AgentRunContext
from src.llm.tool_call_runtime import _dedup_result, invoke_tool


class InvestigationRegressions(unittest.IsolatedAsyncioTestCase):
    def test_eks_evidence_preserves_cluster_coverage_and_projection_rows(self):
        calls = []
        for cluster in ["qa", "sgp", "mena"] + ["dev"] * 15:
            calls.append(
                {
                    "tool": "eks_filter_resources",
                    "input": {
                        "cluster_name": cluster,
                        "kind": "Deployment",
                        "jq_filter": str(len(calls)),
                    },
                    "output": "Filtered deployments\n"
                    + json.dumps(
                        {
                            "jq_filter": "x" * 1800,
                            "output": f"{cluster} version and readiness",
                            "fetch_complete": True,
                            "output_truncated": False,
                        }
                    ),
                }
            )
        summary = shared_evidence(calls, budget=1100)
        for cluster in ("qa", "sgp", "mena", "dev"):
            self.assertIn(f"{cluster} version and readiness", summary)
        self.assertIn("output_truncated=False", summary)

    def test_github_exclusions_cannot_supply_repository_scope(self):
        allowed = {"um-token-validator", "seceng-gateway-enrich-service"}
        for query in (
            "proxystate org:hotstar NOT repo:hotstar/um-token-validator",
            "proxystate org:hotstar",
            "proxystate -repo:hotstar/um-token-validator",
        ):
            self.assertIsNotNone(
                _validate_scope("github", "search_code", {"query": query}, allowed)
            )
        self.assertIsNone(
            _validate_scope(
                "github",
                "search_code",
                {"query": "proxystate repo:hotstar/seceng-gateway-enrich-service"},
                allowed,
            )
        )

    def test_repository_scope_is_a_search_priority_not_an_mcp_allowlist(self):
        self.assertIsNone(
            _validate_scope(
                "github",
                "search_code",
                {"query": "retry repo:hotstar/hs-launchdarkly-golib"},
                {"um-token-validator"},
            )
        )
        self.assertIsNone(
            _validate_scope(
                "github",
                "get_file_contents",
                {"owner": "some-org", "repo": "shared-library", "path": "src/lib.go"},
                {"um-token-validator"},
            )
        )
        self.assertIsNone(
            _validate_scope(
                "sourcebot",
                "grep",
                {"repo": "github.com/some-org/shared-library", "pattern": "retry"},
                {"um-token-validator"},
            )
        )
        self.assertIsNotNone(
            _validate_scope(
                "github", "search_code", {"query": "retry org:some-org"}, set()
            )
        )
        self.assertIsNotNone(
            _validate_scope("sourcebot", "grep", {"pattern": "retry"}, set())
        )

    def test_remote_github_schemas_are_deferred_independently_of_task_wording(self):
        names = [
            "github_search_code",
            "github_get_commit",
            "github_pull_request_read",
            "github_get_me",
        ]
        for query in (
            "Enable enrichment",
            "What version is deployed?",
            "Review PR",
            "Check authentication",
        ):
            self.assertEqual(select_mcp_tool_names(query, names), set())
        self.assertIsNone(_validate_scope("github", "github-get_me", {}, set()))

    async def test_concurrent_equivalent_reads_share_result_across_agents(self):
        state = {}
        tool = SimpleNamespace(
            name="sourcebot_read_file",
            invoke=Mock(return_value="file contents"),
            authorizes_returned_urls=False,
        )
        contexts = [
            SimpleNamespace(context=AgentRunContext(request_state=state))
            for _ in range(2)
        ]
        results = await asyncio.gather(
            invoke_tool(
                contexts[0], tool, {"repo": "example", "ref": None}, quotas=None
            ),
            invoke_tool(
                contexts[1], tool, {"repo": "github.com/hotstar/example"}, quotas=None
            ),
        )
        self.assertEqual(results, ["file contents", "file contents"])
        tool.invoke.assert_called_once()

    async def test_queued_read_waits_for_new_direction_before_spending_provider_calls(
        self,
    ):
        from src.agents.agent_context import planned_task_id

        state = {"_core_peer_guidance": {"t": {"agent": "deployment"}}}
        tool = SimpleNamespace(
            name="sourcebot_read_file",
            invoke=Mock(return_value="read"),
            authorizes_returned_urls=False,
        )
        ctx = SimpleNamespace(
            context=AgentRunContext(
                request_state=state, active_agents=("core", "deployment")
            )
        )
        token = planned_task_id.set("t")
        try:
            skipped = await invoke_tool(ctx, tool, {}, quotas=None)
            self.assertIn("skipped", skipped)
            tool.invoke.assert_not_called()
            state["_core_peer_guidance"]["t"]["delivered"] = True
            self.assertEqual(await invoke_tool(ctx, tool, {}, quotas=None), "read")
        finally:
            planned_task_id.reset(token)

    def test_cached_evidence_is_delivered_to_new_agent(self):
        tool = SimpleNamespace(name="sourcebot_read_file")
        state, log, first_context = {}, [], {}
        args = {
            "repo": "um-token-validator",
            "path": "app/config/config.go",
            "ref": None,
        }
        key, result = _dedup_result(tool, args, state, log, first_context)
        self.assertIsNone(result)
        state["_read_tool_cache"][key] = "CONFIG EVIDENCE"
        first_context[key] = "CONFIG EVIDENCE"
        _, repeated = _dedup_result(tool, args, state, log, first_context)
        self.assertIn("cached result", repeated)
        _, fresh = _dedup_result(
            tool,
            {**args, "repo": "github.com/hotstar/um-token-validator"},
            state,
            log,
            {},
        )
        self.assertEqual(fresh, "CONFIG EVIDENCE")
        self.assertIsNone(_dedup_result(tool, args, {}, [], {})[1])

    def test_followup_keeps_enrich_service_among_later_validator_calls(self):
        calls = [
            {
                "tool": "sourcebot_read_file",
                "input": {"repo": "seceng-gateway-enrich-service", "path": "config.go"},
                "output": "ENRICH SERVICE SETTINGS",
            }
        ]
        calls += [
            {
                "tool": "sourcebot_read_file",
                "input": {"repo": "um-token-validator", "path": f"{i}.go"},
                "output": "validator",
            }
            for i in range(30)
        ]
        self.assertIn("ENRICH SERVICE SETTINGS", format_evidence(calls))
        self.assertFalse(parse_verdict("invalid json")["is_correct"])

    async def test_turn_exhaustion_synthesizes_instead_of_discarding_evidence(self):
        service = ServiceAgent.__new__(ServiceAgent)
        service._agent_key = "auth_services"
        service.config = SimpleNamespace(agent_max_turns=24)
        service._agent = SimpleNamespace(
            clone=lambda **kwargs: SimpleNamespace(tools=kwargs["tools"])
        )
        ctx = AgentContext(query="config across services", agent_role="auth_services")
        ctx.tool_calls_log.append(
            {
                "tool": "sourcebot_read_file",
                "input": {"repo": "seceng-gateway-enrich-service"},
                "output": "ENRICH SETTINGS",
            }
        )
        with patch(
            "src.agents.service_agent.run_agent_in_event_loop",
            new_callable=AsyncMock,
            side_effect=[MaxTurnsExceeded("limit"), '{"draft":"Supported findings"}'],
        ) as run:
            self.assertEqual(await service.run_in_event_loop(ctx), "Supported findings")
            self.assertEqual(run.call_args.args[0].tools, [])
            self.assertIn("ENRICH SETTINGS", run.call_args.args[1])

    def test_exhausted_verification_does_not_claim_correctness(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 2
        ctx = AgentContext(query="config", agent_role="auth_services")
        ctx.request_state["verify_followups_requested"] = 2
        ctx.request_state["collaboration_rounds_used"] = 2
        ctx.verifications.append(
            {"is_correct": False, "issues": ["Enrich-service config missing"]}
        )
        with patch.object(
            verifier,
            "_run_critic",
            return_value={
                "is_correct": False,
                "confidence": 0.0,
                "issues": ["Enrich-service config missing"],
                "next_investigations": ["Read enrich config"],
            },
        ):
            result = verifier.verify(ctx, "Validator config")
        self.assertIn("collaboration round limit", result)
        self.assertNotIn("Enrich-service config missing", result)
        self.assertIn("Enrich-service config missing", ctx.verifications[-1]["issues"])
        self.assertFalse(ctx.verifications[-1]["is_correct"])
        self.assertEqual(ctx.verifications[-1]["confidence"], 0.0)

    def test_final_corrected_draft_does_not_repeat_stale_issues(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 2
        ctx = AgentContext(query="deployment", agent_role="pcomp")
        ctx.request_state["verify_followups_requested"] = 2
        ctx.request_state["collaboration_rounds_used"] = 2
        ctx.verifications.append(
            {"is_correct": False, "issues": ["Missing execution ID"]}
        )
        with patch.object(
            verifier,
            "_run_critic",
            return_value={"is_correct": True, "issues": [], "next_investigations": []},
        ) as critic:
            self.assertEqual(
                verifier.verify(ctx, "Execution abc: PP succeeded"),
                "Execution abc: PP succeeded",
            )
            self.assertEqual(critic.call_args.args[-1], 0)

    async def test_core_followup_keeps_registered_tools_available(self):
        service = ServiceAgent.__new__(ServiceAgent)
        service._agent_key = "auth_services"
        service.config = SimpleNamespace(agent_max_turns=24)
        service._agent = SimpleNamespace(
            tools=["repository_read_files", "eks_list_clusters"]
        )
        ctx = AgentContext(
            query="config", agent_role="auth_services", draft="Existing findings"
        )
        with patch(
            "src.agents.service_agent.run_agent_in_event_loop",
            new_callable=AsyncMock,
            return_value='{"draft":"Corrected findings"}',
        ) as run:
            self.assertEqual(await service.run_in_event_loop(ctx), "Corrected findings")
            self.assertIs(run.call_args.args[0], service._agent)
            self.assertEqual(
                run.call_args.args[0].tools,
                ["repository_read_files", "eks_list_clusters"],
            )
            self.assertEqual(run.call_args.kwargs["max_turns"], 24)

    def test_markdown_formatting_uses_no_model_request(self):
        formatter = ResponseFormatter()
        self.assertFalse(hasattr(formatter, "_agent"))
        self.assertEqual(
            formatter.format_answer(
                "question", "**Evidence** [source](https://example.org)"
            ),
            "**Evidence** [source](https://example.org)",
        )


if __name__ == "__main__":
    unittest.main()
