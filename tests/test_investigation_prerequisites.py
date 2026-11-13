import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agents import ModelResponse, Usage
from agents.exceptions import ModelBehaviorError

from src.agents.agent_context import AgentContext
from src.agents.collaboration import partial_agent_failure
from src.agents.investigation import create_investigation_tools
from src.agents.service_agent import ServiceAgent
from src.agents.task_plan import AgentTask, TaskPlan, _execute_plan
from src.agents.verification_agent import VerificationAgent
from src.llm.agent_audit_hooks import LLMUsageAuditHooks
from src.llm.gateway_responses_model import GatewayResponsesModel, repair_deferred_calls
from src.llm.investigation_budget import InvestigationBudgetExceeded, release_model_input, reserve_model_input
from src.llm.run_context import AgentRunContext, current_request_context
from tests.test_task_plan import fake_agent


class PrerequisiteSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_prerequisite_skips_transitive_dependents_but_not_independent_tasks(self):
        async def blocked(ctx, args):
            return json.dumps({"draft": "Thread read, but the referenced HAR file is unavailable.",
                               "status": "needs_clarification", "blocker": "Need the referenced network log."})

        async def independent(ctx, args):
            return '{"draft":"Independent code finding"}'

        dependent = AsyncMock()
        ctx = AgentContext(query="Investigate a supplied thread", agent_role="core")
        plan = TaskPlan((AgentTask("a", "core", "Read the attachment"),
                         AgentTask("b", "deployment", "Find the identified service", ("a",)),
                         AgentTask("c", "coralogix", "Correlate identified requests", ("b",)),
                         AgentTask("d", "auth_services", "Explain known source behavior")))
        result = await _execute_plan(ctx, plan, agents={
            "core": fake_agent(blocked), "deployment": fake_agent(dependent),
            "coralogix": fake_agent(dependent), "auth_services": fake_agent(independent),
        }, config=SimpleNamespace(router_max_parallel_agents=2, collaboration_max_rounds=3))
        dependent.assert_not_awaited()
        self.assertIn("Independent code finding", result)
        self.assertIn("Not run: deployment", result)
        outcomes = ctx.request_state["_task_results"]
        self.assertEqual(outcomes["a"]["status"], "needs_clarification")
        self.assertEqual(outcomes["b"]["status"], "skipped")
        self.assertEqual(outcomes["c"]["blocked_by"], ["b"])

    async def test_budget_exhausted_between_scheduling_and_dispatch_marks_task_skipped(self):
        from src.agents.task_plan import _run_task

        ctx = AgentContext(query="Question", agent_role="core", request_state={
            "_research_budget_exhausted": True, "_task_results": {},
        })
        reader = AsyncMock()
        await _run_task(ctx, AgentTask("a", "core", "Read artifact"), agents={"core": fake_agent(reader)}, maximum=3)
        reader.assert_not_awaited()
        self.assertEqual(ctx.request_state["_task_results"]["a"]["status"], "skipped")

    async def test_recovered_model_failure_does_not_count_as_successful_prerequisite(self):
        async def partial(ctx, args):
            ctx.context.request_state["_agent_failures"] = {"core": {
                "type": "ModelBehaviorError", "message": "Unbound tool name in model output",
            }}
            return '{"draft":"Partial report, no request identifiers."}'

        dependent = AsyncMock()
        ctx = AgentContext(query="Question", agent_role="core")
        await _execute_plan(ctx, TaskPlan((AgentTask("a", "core", "Find identifiers"),
                                           AgentTask("b", "deployment", "Use identifiers", ("a",)))),
                            agents={"core": fake_agent(partial), "deployment": fake_agent(dependent)},
                            config=SimpleNamespace(router_max_parallel_agents=1, collaboration_max_rounds=3))
        dependent.assert_not_awaited()
        self.assertEqual(ctx.request_state["_task_results"]["a"]["status"], "failed")
        self.assertIn("Unbound tool", ctx.request_state["_task_results"]["a"]["blocker"])

    async def test_unresolved_evidence_check_is_not_a_successful_prerequisite(self):
        async def partial(ctx, args):
            ctx.context.request_state["_investigations"] = {"core": {"checks": [{
                "id": "artifact", "question": "Read network logs", "status": "open", "finding": "",
            }]}}
            return '{"draft":"Only the message text was read."}'

        dependent = AsyncMock()
        ctx = AgentContext(query="Question", agent_role="core")
        await _execute_plan(ctx, TaskPlan((AgentTask("a", "core", "Read files"),
                                           AgentTask("b", "deployment", "Find workload", ("a",)))),
                            agents={"core": fake_agent(partial), "deployment": fake_agent(dependent)},
                            config=SimpleNamespace(router_max_parallel_agents=1, collaboration_max_rounds=3))
        dependent.assert_not_awaited()


class ErrorAndBudgetTests(unittest.TestCase):
    def setUp(self):
        self.run = AgentRunContext(active_agents=("core",))
        self.token = current_request_context.set(self.run)

    def tearDown(self):
        current_request_context.reset(self.token)

    def test_error_after_completed_response_keeps_exact_cause_and_usage(self):
        entry = {"status": "completed", "response_id": "response-1", "raw_usage": {"input_tokens": 123}}
        self.run.audit_prev_request = entry
        LLMUsageAuditHooks.record_error(self.run, ModelBehaviorError("Tool 'slack_read_file' not found."))
        self.assertEqual(entry["status"], "error")
        self.assertEqual(entry["error_type"], "ModelBehaviorError")
        self.assertIn("slack_read_file", entry["error"])
        self.assertEqual(entry["raw_usage"]["input_tokens"], 123)
        self.assertIn("slack_read_file", self.run.request_state["trace"][-1]["message"])

    def test_error_without_active_audit_record_is_retained_and_redacted(self):
        with patch.dict("os.environ", {"EXAMPLE_API_KEY": "sensitive-example"}):
            LLMUsageAuditHooks.record_error(self.run, RuntimeError("Failure with sensitive-example"))
        self.assertNotIn("sensitive-example", json.dumps(self.run.request_state))
        self.assertEqual(self.run.request_state["_agent_failures"]["core"]["type"], "RuntimeError")

    def test_parallel_requests_reserve_shared_headroom_and_release_actual_usage(self):
        self.run.request_state["_investigation_max_input_tokens"] = 10000
        tracker = SimpleNamespace(llm_requests=[{"raw_usage": {"input_tokens": 4000}}],
                                  get_totals=lambda: {"total_input_tokens": 6000})
        with patch("src.llm.investigation_budget.get_token_tracker", return_value=tracker):
            reservation = reserve_model_input(["tool"], "short question", "short instructions")
            self.assertEqual(reservation, 4000)
            with self.assertRaises(InvestigationBudgetExceeded):
                reserve_model_input(["tool"], "another question", "instructions")
            release_model_input(reservation, ModelResponse(output=[], usage=Usage(input_tokens=4000), response_id=None))
        self.assertEqual(self.run.request_state["_budget_reserved_input"], 0)
        self.assertEqual(self.run.request_state["_budget_completed_input"], 10000)

    def test_provider_failure_releases_reserved_tokens(self):
        self.run.request_state["_investigation_max_input_tokens"] = 1000
        tracker = SimpleNamespace(llm_requests=[{"raw_usage": {"input_tokens": 100}}],
                                  get_totals=lambda: {"total_input_tokens": 0})
        model = GatewayResponsesModel.__new__(GatewayResponsesModel)
        with patch("src.llm.investigation_budget.get_token_tracker", return_value=tracker), patch(
            "agents.models.openai_responses.OpenAIResponsesModel.get_response",
            new=AsyncMock(side_effect=RuntimeError("offline")),
        ):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                asyncio.run(model.get_response(tools=[SimpleNamespace(name="repository_search")]))
        self.assertEqual(self.run.request_state["_budget_reserved_input"], 0)

    def test_tool_free_finalization_has_no_unlimited_budget_exemption(self):
        self.run.request_state["_investigation_max_input_tokens"] = 1000
        tracker = SimpleNamespace(llm_requests=[{"raw_usage": {"input_tokens": 100}}],
                                  get_totals=lambda: {"total_input_tokens": 999})
        with patch("src.llm.investigation_budget.get_token_tracker", return_value=tracker):
            with self.assertRaises(InvestigationBudgetExceeded):
                reserve_model_input([], "finalize", "instructions")

    def test_budget_stop_does_not_run_agent_recovery_collation_or_verification_models(self):
        self.run.request_state["_research_budget_exhausted"] = True
        agent = SimpleNamespace(name="core", clone=Mock())
        with patch("src.agents.collaboration.Runner.run", new=AsyncMock()) as runner:
            output = asyncio.run(partial_agent_failure(
                SimpleNamespace(context=self.run), InvestigationBudgetExceeded("No remaining research budget"), agent=agent,
            ))
        runner.assert_not_awaited()
        self.assertIn("research budget", output)
        ctx = AgentContext(query="Question", agent_role="core", request_state=self.run.request_state)
        core = ServiceAgent.__new__(ServiceAgent)
        with patch("src.agents.service_agent.run_agent") as model:
            self.assertEqual(core.collate(ctx, "Supported findings"), "Supported findings")
        model.assert_not_called()
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        with patch.object(verifier, "_run_critic") as critic:
            self.assertIn("Supported findings", verifier.verify(ctx, "Supported findings"))
        critic.assert_not_called()

    def test_deferred_call_activates_schema_without_executing_unvalidated_arguments(self):
        self.run.request_state["_available_tool_names"] = ["slack_read_file"]
        call = SimpleNamespace(type="function_call", name="slack-slack-read-file", arguments='{"bad":"arguments"}')
        repair_deferred_calls([call], {"discover_tools", "slack_read_link"})
        self.assertEqual(call.name, "discover_tools")
        self.assertEqual(json.loads(call.arguments)["activate"], ["slack_read_file"])
        self.assertNotIn("bad", call.arguments)

    def test_unknown_tool_is_only_searched_and_cannot_be_activated(self):
        self.run.request_state["_available_tool_names"] = ["slack_read_file"]
        call = SimpleNamespace(type="function_call", name="slack_delete_everything", arguments="{}")
        repair_deferred_calls([call], {"discover_tools"})
        self.assertEqual(json.loads(call.arguments)["activate"], [])

    def test_check_dependencies_cannot_form_a_cycle(self):
        update = create_investigation_tools()[0]
        result = update.invoke({"checks": [
            {"id": "a", "question": "First", "status": "blocked", "blocked_by": ["b"], "finding": "Waiting for b"},
            {"id": "b", "question": "Second", "status": "blocked", "blocked_by": ["a"], "finding": "Waiting for a"},
        ]})
        self.assertIn("cannot form a cycle", result)
        self.assertNotIn("_investigations", self.run.request_state)

    def test_missing_inputs_can_block_dependent_checks_without_false_capability_claim(self):
        self.run.request_state["_available_tool_names"] = ["eks_inspect_workload"]
        update = create_investigation_tools()[0]
        result = update.invoke({"checks": [
            {"id": "service", "question": "Which service?", "status": "needs_clarification", "finding": "Endpoint missing"},
            {"id": "image", "question": "Which image?", "status": "blocked", "blocked_by": ["service"],
             "finding": "Need the service before choosing a workload"},
        ]})
        self.assertFalse(result.startswith("Error"), result)
        self.assertEqual(self.run.request_state["_investigations"]["core"]["checks"][1]["blocked_by"], ["service"])
        invalid = update.invoke({"checks": [{"id": "wrong", "question": "Missing tool?", "status": "blocked",
                                            "missing_capability": "eks", "finding": "Endpoint missing"}]})
        self.assertIn("eks is available", invalid)


class BudgetSummaryTests(unittest.TestCase):
    def test_final_budget_summary_keeps_supported_finding_and_gap_without_raw_payloads(self):
        from src.agents.task_outcome import budget_summary

        state = {
            '_task_results': {'a': {'status': 'skipped', 'findings': 'Raw internal task instructions'}},
            '_investigations': {'core': {'checks': [
                {'id': 'code', 'status': 'checked', 'finding': 'The endpoint validates the user token.'},
                {'id': 'trace', 'status': 'needs_clarification',
                 'finding': 'The referenced network attachment is inaccessible.'},
            ]}},
        }
        summary = budget_summary(state, 'Raw tool payload ' * 1000)
        self.assertIn('validates the user token', summary)
        self.assertIn('network attachment is inaccessible', summary)
        self.assertNotIn('Raw', summary)
        self.assertLess(len(summary), 500)

    def test_finalization_budget_rejection_preserves_findings_without_a_second_model(self):
        core = ServiceAgent.__new__(ServiceAgent)
        core._agent = Mock()
        core._architecture_context = Mock(return_value='orientation')
        ctx = AgentContext(query='Question', agent_role='core')
        with patch('src.agents.service_agent.run_agent', side_effect=InvestigationBudgetExceeded('Budget headroom')) as model:
            self.assertEqual(core.collate(ctx, 'Supported finding'), 'Supported finding')
        model.assert_called_once()

    def test_clarification_in_prerequisite_stops_research_rounds(self):
        from src.agents.investigation import completion_gap

        ctx = AgentContext(query='Question', agent_role='core', request_state={'_task_results': {
            'a': {'agent': 'auth_services', 'status': 'needs_clarification', 'blocker': 'Need the attachment file ID'},
            'b': {'agent': 'deployment', 'status': 'skipped', 'blocker': 'Needs a'},
        }})
        gap = completion_gap(ctx)
        self.assertEqual(gap['status'], 'needs_clarification')
        self.assertEqual(gap['next_investigations'], [])
        self.assertIn('file ID', gap['blocker'])
