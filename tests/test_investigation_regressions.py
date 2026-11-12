import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agents.exceptions import MaxTurnsExceeded

from src.agents.agent_context import AgentContext
from src.agents.agent_router import AgentRouter
from src.agents.response_formatter import ResponseFormatter
from src.agents.service_agent import ServiceAgent
from src.agents.tool_selection import select_mcp_tool_names
from src.agents.verification_agent import VerificationAgent
from src.agents.verification_runtime import format_evidence, parse_verdict
from src.integrations.read_only_mcp_client import _validate_scope
from src.llm.tool_call_runtime import _dedup_result


class InvestigationRegressions(unittest.TestCase):
    def test_technology_keywords_do_not_establish_service_ownership(self):
        route = AgentRouter._route_by_clear_ownership
        for question in (
            "what metrics i can use for getting how many gql queries are deduped",
            "GraphQL query deduplication metrics",
            "widget query de-duplication count",
            "GraphQL metrics",
            "How are queries batched?",
        ):
            self.assertIsNone(route(question))
        for question in (
            "Apollo Router query deduplication metric",
            "Rust GQL router in-flight subgraph dedupe",
            "GraphQL DDS timeouts",
        ):
            self.assertEqual(route(question), "gql_router")

    def test_github_exclusions_cannot_supply_repository_scope(self):
        allowed = {"um-token-validator", "seceng-gateway-enrich-service"}
        for query in (
            "proxystate org:hotstar NOT repo:hotstar/um-token-validator",
            "proxystate org:hotstar",
            "proxystate -repo:hotstar/um-token-validator",
        ):
            self.assertIsNotNone(_validate_scope("github", "search_code", {"query": query}, allowed))
        self.assertIsNone(
            _validate_scope(
                "github", "search_code", {"query": "proxystate repo:hotstar/seceng-gateway-enrich-service"}, allowed
            )
        )

    def test_github_tools_match_deployment_and_review_tasks(self):
        names = [
            "github_search_code",
            "github_get_file_contents",
            "github_get_commit",
            "github_list_commits",
            "github_pull_request_read",
            "github_search_pull_requests",
            "github_get_me",
            "harness_get",
            "eks_filter_resources",
        ]
        self.assertIn("github_search_code", select_mcp_tool_names("Enable enrichment flags for new platform", names))
        deployed = select_mcp_tool_names("What version is deployed in prod?", names)
        self.assertIn("github_get_commit", deployed)
        self.assertIn("github_get_file_contents", deployed)
        self.assertNotIn("harness_get", deployed)
        review = select_mcp_tool_names("Review PR for a failed pipeline", names)
        self.assertIn("github_pull_request_read", review)
        self.assertIn("github_get_file_contents", review)
        self.assertIn("github_get_me", select_mcp_tool_names("Check Github authentication", names))
        self.assertIsNone(_validate_scope("github", "github-get_me", {}, set()))

    def test_cached_evidence_is_delivered_to_new_agent(self):
        tool = SimpleNamespace(name="sourcebot_read_file")
        state, log, first_context = {}, [], {}
        args = {"repo": "um-token-validator", "path": "app/config/config.go", "ref": None}
        key, result = _dedup_result(tool, args, state, log, first_context)
        self.assertIsNone(result)
        state["_read_tool_cache"][key] = "CONFIG EVIDENCE"
        first_context[key] = "CONFIG EVIDENCE"
        _, repeated = _dedup_result(tool, args, state, log, first_context)
        self.assertIn("cached result", repeated)
        _, fresh = _dedup_result(tool, {**args, "repo": "github.com/hotstar/um-token-validator"}, state, log, {})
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
            {"tool": "sourcebot_read_file", "input": {"repo": "um-token-validator", "path": f"{i}.go"}, "output": "validator"}
            for i in range(30)
        ]
        self.assertIn("ENRICH SERVICE SETTINGS", format_evidence(calls))
        self.assertFalse(parse_verdict("invalid json")["is_correct"])

    def test_turn_exhaustion_synthesizes_instead_of_discarding_evidence(self):
        service = ServiceAgent.__new__(ServiceAgent)
        service._agent_key = "auth_services"
        service.config = SimpleNamespace(agent_max_turns=24)
        service._agent = SimpleNamespace(clone=lambda **kwargs: SimpleNamespace(tools=kwargs["tools"]))
        ctx = AgentContext(query="config across services", agent_role="auth_services")
        ctx.tool_calls_log.append(
            {"tool": "sourcebot_read_file", "input": {"repo": "seceng-gateway-enrich-service"}, "output": "ENRICH SETTINGS"}
        )
        with patch(
            "src.agents.service_agent.run_agent", side_effect=[MaxTurnsExceeded("limit"), '{"draft":"Supported findings"}']
        ) as run:
            self.assertEqual(service.run(ctx), "Supported findings")
            self.assertEqual(run.call_args.args[0].tools, [])
            self.assertIn("ENRICH SETTINGS", run.call_args.args[1])

    def test_exhausted_verification_does_not_claim_correctness(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 2
        ctx = AgentContext(query="config", agent_role="auth_services")
        ctx.request_state["verify_followups_requested"] = 2
        ctx.request_state["collaboration_rounds_used"] = 2
        ctx.verifications.append({"is_correct": False, "issues": ["Enrich-service config missing"]})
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
        ctx.verifications.append({"is_correct": False, "issues": ["Missing execution ID"]})
        with patch.object(
            verifier, "_run_critic", return_value={"is_correct": True, "issues": [], "next_investigations": []}
        ) as critic:
            self.assertEqual(verifier.verify(ctx, "Execution abc: PP succeeded"), "Execution abc: PP succeeded")
            self.assertEqual(critic.call_args.args[-1], 0)

    def test_verifier_text_correction_has_no_tools_or_extra_research(self):
        service = ServiceAgent.__new__(ServiceAgent)
        service._agent_key = "auth_services"
        service.config = SimpleNamespace(agent_max_turns=24)
        service._agent = SimpleNamespace(clone=lambda **kwargs: SimpleNamespace(tools=kwargs["tools"]))
        ctx = AgentContext(query="config", agent_role="auth_services", draft="Existing findings")
        ctx.verifications.append(
            {"is_correct": False, "issues": ["Clarify existing path evidence"], "next_investigations": []}
        )
        with patch("src.agents.service_agent.run_agent", return_value='{"draft":"Corrected findings"}') as run:
            self.assertEqual(service.run(ctx), "Corrected findings")
            self.assertEqual(run.call_args.args[0].tools, [])
            self.assertEqual(run.call_args.kwargs["max_turns"], 1)

    def test_markdown_formatting_uses_no_model_request(self):
        formatter = ResponseFormatter()
        self.assertFalse(hasattr(formatter, "_agent"))
        self.assertEqual(
            formatter.format_answer("question", "**Evidence** [source](https://example.org)"),
            "**Evidence** [source](https://example.org)",
        )


if __name__ == "__main__":
    unittest.main()
