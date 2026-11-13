import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agents.run_config import ModelInputData

from src.agents.agent_context import AgentContext
from src.agents.investigation import (
    completion_gap,
    create_investigation_tools,
    requested_evidence,
)
from src.agents.orchestrator_agent import OrchestratorAgent
from src.agents.task_plan import single_task_plan
from src.agents.response_formatter import ResponseFormatter
from src.agents.tool_selection import select_mcp_tool_names
from src.agents.verification_agent import VerificationAgent
from src.llm.evidence_compaction import compact_model_input, evidence_slice
from src.llm.investigation_budget import (
    InvestigationBudgetExceeded,
    check_investigation_budget,
)
from src.llm.run_context import AgentRunContext, current_request_context


class CompletionTests(unittest.TestCase):
    def test_explicitly_excluded_work_does_not_activate_its_tool_schemas(self):
        names = ["repository_search", "repository_read_files", "github_search_code", "eks_filter_resources", "harness_get"]
        selected = select_mcp_tool_names("Read current flag configuration. Pod adoption is not requested.", names)
        self.assertNotIn("eks_filter_resources", selected)
        selected = select_mcp_tool_names("Explain config; do not check deployment history", names)
        self.assertNotIn("harness_get", selected)
        self.assertIn("eks_filter_resources", select_mcp_tool_names("Why is the deployment not running?", names))

    def test_current_configuration_cannot_be_satisfied_by_static_files(self):
        ctx = AgentContext(query="Is the new client feature enabled?", agent_role="pcomp")
        ctx.tool_calls_log.append({"tool": "repository_read_files", "output": "enabled=false"})
        verdict = completion_gap(ctx)
        self.assertEqual(verdict["status"], "continue")
        self.assertIn("live configuration", verdict["next_investigations"][0])
        ctx.tool_calls_log.append({"tool": "ld_get_flag", "output": "Error: unauthorized"})
        self.assertIsNotNone(completion_gap(ctx))
        ctx.tool_calls_log.append({"tool": "ld_list_environments", "output": "qa,prod"})
        self.assertIsNotNone(completion_gap(ctx))
        ctx.tool_calls_log.append({"tool": "ld_get_flag", "output": "actual scoped targeting"})
        self.assertIsNone(completion_gap(ctx))

    def test_behavior_explanations_do_not_require_unrelated_live_reads(self):
        for query in (
            "How does client enrichment work?",
            "Explain whether it is enabled in the code",
            "What config keys implement selective enrichment?",
        ):
            self.assertIsNone(requested_evidence(query))
            self.assertIsNone(completion_gap(AgentContext(query=query, agent_role="auth_services")))

    def test_open_override_dependency_remains_a_gap_even_after_a_live_read(self):
        ctx = AgentContext(query="What is the current configuration?", agent_role="pcomp")
        ctx.tool_calls_log.append({"tool": "ld_get_flag", "output": "first flag"})
        ctx.request_state["_investigations"] = {
            "pcomp": {
                "question_type": "current_configuration",
                "checks": [
                    {
                        "id": "override",
                        "question": "Resolve context override",
                        "status": "open",
                        "next_check": "ld_get_flag with discovered prerequisite key",
                    }
                ],
            }
        }
        verdict = completion_gap(ctx)
        self.assertEqual(verdict["next_investigations"], ["ld_get_flag with discovered prerequisite key"])

    def test_discovery_is_not_deployment_evidence(self):
        ctx = AgentContext(query="What is the current deployed version?", agent_role="deployment")
        ctx.tool_calls_log.append({"tool": "eks_list_clusters", "output": "clusters"})
        self.assertIsNotNone(completion_gap(ctx))
        ctx.tool_calls_log.append({"tool": "eks_filter_resources", "input": {"cluster_name": "qa"}, "output": "image"})
        self.assertIsNone(completion_gap(ctx))

    def test_missing_live_read_prevents_critic_from_accepting_a_narrowed_answer(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        ctx = AgentContext(query="Check whether the new platform is enabled", agent_role="auth_services")
        with patch.object(verifier, "_run_critic") as critic:
            self.assertIsNone(verifier.verify(ctx, "No in repository defaults."))
        critic.assert_not_called()
        self.assertEqual(ctx.verifications[-1]["status"], "continue")

    def test_clarification_is_not_success_even_if_critic_accepts_partial_facts(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        ctx = AgentContext(query="Is this enabled?", agent_role="pcomp")
        ctx.request_state["_investigations"] = {
            "pcomp": {
                "checks": [
                    {
                        "id": "target",
                        "question": "Which environment?",
                        "status": "needs_clarification",
                        "finding": "Which environment should I check?",
                    }
                ]
            }
        }
        with patch.object(
            verifier, "_run_critic", return_value={"is_correct": True, "status": "complete", "next_investigations": []}
        ):
            answer = verifier.verify(ctx, "Repository defaults exclude it. Which environment should I check?")
        self.assertIn("Which environment", answer)
        self.assertEqual(ctx.verifications[-1]["status"], "needs_clarification")
        self.assertFalse(ctx.verifications[-1]["is_correct"])

    def test_verification_is_one_tool_free_review_with_compact_evidence(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        verifier._tool_catalog = {}
        verifier._agent = SimpleNamespace(clone=lambda **kwargs: SimpleNamespace(**kwargs))
        ctx = AgentContext(query="Explain implementation", agent_role="pcomp")
        ctx.tool_calls_log.append({"tool": "repository_read_files", "output": "source" * 10000})
        with patch("src.agents.verification_agent.run_agent", return_value='{"is_correct":true,"status":"complete"}') as run:
            verifier._run_critic(ctx, "supported finding", 3)
        self.assertEqual(run.call_args.args[0].tools, [])
        self.assertEqual(run.call_args.kwargs["max_turns"], 1)
        self.assertLess(len(run.call_args.args[1]), 16000)


class ChecklistTests(unittest.TestCase):
    def setUp(self):
        self.run = AgentRunContext(
            request_state={"_available_tool_names": ["ld_get_flag", "repository_read_files"]}, active_agents=("auth_services",)
        )
        self.token = current_request_context.set(self.run)
        self.tool = create_investigation_tools()[0]

    def tearDown(self):
        current_request_context.reset(self.token)

    def update(self, **changes):
        check = {"id": "override", "question": "Read override", "status": "open"}
        check.update(changes)
        return self.tool.invoke({"question_type": "current_configuration", "checks": [check]})

    def test_cannot_close_check_without_actual_evidence(self):
        self.assertIn("Error:", self.update(status="checked", evidence_tools=["ld_get_flag"]))
        self.run.tool_calls_log.append({"tool": "ld_get_flag", "output": "targeting"})
        self.assertNotIn("Error:", self.update(status="checked", evidence_tools=["ld_get_flag"], finding="Targeting read"))

    def test_unattempted_available_source_is_not_a_blocker(self):
        self.assertIn("unattempted", self.update(status="blocked", evidence_tools=["ld_get_flag"], finding="Unavailable"))
        self.run.tool_calls_log.append({"tool": "ld_get_flag", "output": "Error: HTTP 403"})
        self.assertNotIn("Error:", self.update(status="blocked", evidence_tools=["ld_get_flag"], finding="HTTP 403"))

    def test_new_update_cannot_silently_remove_existing_gap(self):
        self.update()
        self.tool.invoke(
            {
                "question_type": "current_configuration",
                "checks": [
                    {
                        "id": "scope",
                        "question": "Environment",
                        "status": "needs_clarification",
                        "finding": "Which environment?",
                    }
                ],
            }
        )
        checks = self.run.request_state["_investigations"]["auth_services"]["checks"]
        self.assertEqual({check["id"] for check in checks}, {"override", "scope"})


class CompactionTests(unittest.TestCase):
    def test_old_payloads_compact_but_calls_recent_results_and_full_cache_survive(self):
        run = AgentRunContext()
        items = []
        for index in range(12):
            items.extend(
                [
                    {"type": "function_call", "name": "read", "call_id": str(index), "arguments": "{}"},
                    {
                        "type": "function_call_output",
                        "call_id": str(index),
                        "output": "prefix" + "x" * 8000 + "needle=enabled" + "y" * 8000,
                    },
                ]
            )
        original = json.loads(json.dumps(items))
        data = SimpleNamespace(
            context=run,
            agent=SimpleNamespace(tools=[SimpleNamespace(name="read_investigation_evidence")]),
            model_data=ModelInputData(input=items, instructions="original instructions"),
        )
        result = compact_model_input(data)
        self.assertEqual(items, original)
        self.assertEqual(result.instructions, "original instructions")
        self.assertEqual(result.input[-16:], items[-16:])
        self.assertEqual(result.input[0], items[0])
        self.assertIn("evidence_id=0", result.input[1]["output"])
        self.assertIn("needle=enabled", evidence_slice(run.request_state, "0", "needle"))
        self.assertLess(len(json.dumps(result.input)), len(json.dumps(items)) * 0.8)

    def test_no_compaction_without_cache_reader_or_for_small_context(self):
        for output, reader in (("small", True), ("x" * 50000, False)):
            data = SimpleNamespace(
                context=AgentRunContext(),
                agent=SimpleNamespace(tools=[SimpleNamespace(name="read_investigation_evidence")] if reader else []),
                model_data=ModelInputData(
                    input=[{"type": "function_call_output", "call_id": "1", "output": output}], instructions=""
                ),
            )
            self.assertIs(compact_model_input(data), data.model_data)


class WorkflowTests(unittest.TestCase):
    def orchestrator(self, agent, verifier):
        orchestrator = OrchestratorAgent.__new__(OrchestratorAgent)
        orchestrator._config = SimpleNamespace(collaboration_max_rounds=3, investigation_max_input_tokens=400000)
        agent.get_info = Mock(return_value={"agent": "pcomp"})
        orchestrator._router = SimpleNamespace(
            plan=Mock(return_value=single_task_plan("pcomp", "Answer the question")),
            execute_plan=Mock(side_effect=lambda ctx, plan: agent.run(ctx)),
            follow_up=Mock(side_effect=agent.run),
            get_info=Mock(return_value={"agent": "core"}),
            collate=Mock(side_effect=lambda ctx, draft: draft),
        )
        orchestrator._team = SimpleNamespace(
            prepare_tool_selection=lambda query: {},
            available_tool_names=lambda: ["ld_get_flag"],
            verification=verifier,
            formatting=ResponseFormatter(),
            schedule_learning_review=Mock(),
        )
        return orchestrator

    def test_plan_investigate_collate_verify_then_format_order(self):
        events = []
        agent = SimpleNamespace(run=Mock(side_effect=lambda ctx: events.append("investigate") or "raw findings"))
        verifier = SimpleNamespace(verify=Mock(side_effect=lambda ctx, draft: events.append("verify") or draft))
        orchestrator = self.orchestrator(agent, verifier)
        orchestrator._router.plan.side_effect = lambda *args, **kwargs: (
            events.append("plan") or single_task_plan("pcomp", "Find the relevant implementation")
        )
        orchestrator._router.collate.side_effect = lambda ctx, draft: events.append("collate") or "collated findings"
        orchestrator._team.formatting = SimpleNamespace(
            format_answer=Mock(side_effect=lambda *args, **kwargs: events.append("format") or "formatted findings")
        )
        result = orchestrator._process_query("Explain composition").to_dict()
        self.assertEqual(events, ["plan", "investigate", "collate", "verify", "format"])
        self.assertEqual(result["response"], "formatted findings")
        self.assertEqual(result["task_plan"]["tasks"][0]["agent"], "pcomp")

    def test_static_answer_is_collated_but_not_accepted_until_live_evidence(self):
        calls = []

        def investigate(ctx):
            calls.append(ctx)
            if len(calls) == 1:
                ctx.tool_calls_log.append({"tool": "repository_read_files", "output": "default disabled"})
                return "Disabled in defaults."
            ctx.tool_calls_log.append({"tool": "ld_get_flag", "output": "scoped actual enabled"})
            return "Enabled in the scoped flag targeting."

        agent = SimpleNamespace(run=Mock(side_effect=investigate))
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        verifier._run_critic = Mock(return_value={"is_correct": True, "status": "complete", "next_investigations": []})
        orchestrator = self.orchestrator(agent, verifier)
        result = orchestrator._process_query("Is the new client feature enabled?").to_dict()
        self.assertEqual(result["response"], "Enabled in the scoped flag targeting.")
        self.assertEqual(agent.run.call_count, 2)
        self.assertEqual(orchestrator._router.collate.call_count, 2)
        self.assertEqual(verifier._run_critic.call_count, 1)
        orchestrator._team.schedule_learning_review.assert_not_called()

    def test_wording_correction_does_not_restart_the_investigator(self):
        agent = SimpleNamespace(run=Mock(return_value="supported findings"))
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        verifier._run_critic = Mock(
            side_effect=[
                {"is_correct": False, "status": "continue", "issues": ["Narrow this statement"], "next_investigations": []},
                {"is_correct": True, "status": "complete", "issues": [], "next_investigations": []},
            ]
        )
        orchestrator = self.orchestrator(agent, verifier)
        orchestrator._router.collate.side_effect = ["supported findings", "corrected findings"]
        result = orchestrator._process_query("Explain how the cache works").to_dict()
        self.assertEqual(result["response"], "corrected findings")
        agent.run.assert_called_once()


class BudgetTests(unittest.TestCase):
    def test_shared_budget_stops_research_but_allows_final_synthesis(self):
        run = AgentRunContext(request_state={"_investigation_max_input_tokens": 400000})
        token = current_request_context.set(run)
        try:
            with patch(
                "src.llm.investigation_budget.get_token_tracker",
                return_value=SimpleNamespace(get_totals=lambda: {"total_input_tokens": 400001}),
            ):
                with self.assertRaises(InvestigationBudgetExceeded):
                    check_investigation_budget(["repository_search"])
                check_investigation_budget([])
            self.assertTrue(run.request_state["_research_budget_exhausted"])
        finally:
            current_request_context.reset(token)

    def test_zero_budget_setting_disables_budget_stop(self):
        run = AgentRunContext(request_state={"_investigation_max_input_tokens": 0})
        token = current_request_context.set(run)
        try:
            with patch(
                "src.llm.investigation_budget.get_token_tracker",
                return_value=SimpleNamespace(get_totals=lambda: {"total_input_tokens": 9000000}),
            ):
                check_investigation_budget(["ld_get_flag"])
            self.assertNotIn("_research_budget_exhausted", run.request_state)
        finally:
            current_request_context.reset(token)
