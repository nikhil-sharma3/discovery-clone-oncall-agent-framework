import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agents import Agent
from agents.tool_context import ToolContext
from src.agents.agent_context import AgentContext, planned_task_id
from src.agents.agent_routing_config import CORE_PLANNING_PROMPT, SERVICE_AGENT_PROMPTS
from src.agents.collaboration import guarded_delegation
from src.agents.core_coordinator import CoreCoordinator
from src.agents.service_agent import ServiceAgent
from src.agents.task_plan import (
    AgentTask,
    TaskPlan,
    _execute_plan,
    _preload_task_provider_tools,
    _tool_matches_task_environment,
    parse_plan,
)
from src.config import Config


def entry(
    name="t1", agent="auth_services", task="Inspect the relevant code", depends=None
):
    return dict(id=name, agent=agent, task=task, depends_on=depends or [])


def fake_agent(invoke):
    def as_tool(**kwargs):
        return SimpleNamespace(name=kwargs["tool_name"], on_invoke_tool=invoke)

    async def run_in_event_loop(ctx, *, active_agents=None):
        run = SimpleNamespace(
            request_state=ctx.request_state,
            tool_calls_log=ctx.tool_calls_log,
            active_agents=active_agents or (ctx.agent_role,),
            progress_callback=ctx.progress_callback,
        )
        return await invoke(
            SimpleNamespace(context=run),
            json.dumps({"input": ctx.query, "evidence": run.tool_calls_log}),
        )

    return SimpleNamespace(
        as_tool=as_tool,
        run_in_event_loop=run_in_event_loop,
        _parse_draft=ServiceAgent._parse_draft,
    )


class PlannerTests(unittest.TestCase):
    def router(self, response):
        router = CoreCoordinator.__new__(CoreCoordinator)
        router._config = Config(databases=[], api_port=8080)
        router._team = SimpleNamespace(
            core_planning_tools=Mock(return_value=["github reader"])
        )
        router._agents = {
            "core": SimpleNamespace(plan_tasks=Mock(return_value=json.dumps(response)))
        }
        return router

    def test_full_thread_and_architecture_reach_planner_even_with_explicit_service_keywords(
        self,
    ):
        router = self.router({"tasks": [entry()]})
        query = "Earlier: the auth deployment is healthy in PP.\n## Current question\nWhy is enrichment missing?"
        ctx = AgentContext(query=query, agent_role="core")
        self.assertEqual(router.plan(query, ctx=ctx).tasks[0].agent, "auth_services")
        kwargs = router._agents["core"].plan_tasks.call_args.kwargs
        self.assertIs(router._agents["core"].plan_tasks.call_args.args[0], ctx)
        self.assertIn("depends_on", kwargs["instructions"])
        self.assertIn("launchdarkly", kwargs["instructions"])
        self.assertEqual(kwargs["tools"], ["github reader"])
        self.assertEqual(kwargs["maximum_tasks"], router._config.core_max_tasks)

    def test_each_planned_agent_searches_learning_before_its_task_runs(self):
        async def run_core(task_ctx, *, active_agents=None):
            self.assertEqual(
                task_ctx.request_state["_agent_approved_learning_context"]["core"],
                "## Relevant learning\nlearning_id: learning-1\n\nUse the known query pattern.",
            )
            return "Task completed"

        search_calls = []

        def learning_search(role, question, state):
            search_calls.append((role, question, state))
            return "## Relevant learning\nlearning_id: learning-1\n\nUse the known query pattern."

        ctx = AgentContext(query="Investigate this", agent_role="core")
        result = asyncio.run(
            _execute_plan(
                ctx,
                TaskPlan((AgentTask("t1", "core", "Check the focused issue"),)),
                agents={"core": SimpleNamespace(run_in_event_loop=run_core)},
                config=SimpleNamespace(core_max_parallel_agents=1),
                learning_search=learning_search,
            )
        )

        self.assertIn("Task completed", result)
        self.assertEqual(len(search_calls), 1)
        self.assertEqual(search_calls[0][:2], ("core", "Check the focused issue"))

    def test_coralogix_preload_respects_production_scope(self):
        self.assertTrue(
            _tool_matches_task_environment(
                "query_coralogix_prod_promql_range",
                "coralogix",
                "SGP production memory trend",
            )
        )
        self.assertFalse(
            _tool_matches_task_environment(
                "query_coralogix_nonprod_promql_range",
                "coralogix",
                "SGP production memory trend",
            )
        )

    def test_core_planning_prompt_retains_scope_and_troubleshooting_guidance(self):
        self.assertIn(
            "both the team lead and the initial investigation planner",
            CORE_PLANNING_PROMPT,
        )
        self.assertIn("bounded evidence pass", CORE_PLANNING_PROMPT)
        self.assertIn("Cross-service architecture context", CORE_PLANNING_PROMPT)
        self.assertIn("Every substantive query", CORE_PLANNING_PROMPT)
        self.assertIn("Resolve material environment ambiguity", CORE_PLANNING_PROMPT)
        self.assertIn("do not load unrelated context", SERVICE_AGENT_PROMPTS["core"])
        self.assertIn(
            "plan the evidence checks needed to test plausible causes",
            CORE_PLANNING_PROMPT,
        )
        self.assertIn(
            "historical telemetry and deployment/version chronology independent",
            CORE_PLANNING_PROMPT,
        )
        self.assertNotIn(
            "Interpret user scope literally and narrowly", CORE_PLANNING_PROMPT
        )
        self.assertIn("preserve the original goal", CORE_PLANNING_PROMPT)

    def test_invalid_plan_falls_back_to_one_core_investigation_without_retry(self):
        for response in (
            None,
            {"tasks": []},
            {"tasks": [entry(agent="unknown")]},
            {"tasks": [entry(depends=["t2"]), entry("t2", "launchdarkly")]},
        ):
            with self.subTest(response=response):
                router = self.router(response)
                ctx = AgentContext(query="question", agent_role="core")
                self.assertEqual(
                    router.plan("question", ctx=ctx).tasks[0].agent, "core"
                )
                router._agents["core"].plan_tasks.assert_called_once()

    def test_duplicate_agents_ids_and_oversized_plans_are_rejected(self):
        for tasks in (
            [entry(), entry("t2")],
            [entry(), entry(agent="deployment")],
            [entry(task=" ")],
        ):
            with self.assertRaises(ValueError):
                parse_plan({"tasks": tasks}, maximum=4)
        with self.assertRaises(ValueError):
            parse_plan({"tasks": [entry(), entry("t2", "deployment")]}, maximum=1)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def context(self):
        return AgentContext(
            query="Original user query and thread context",
            agent_role="core",
            request_state={"query": "Original user query and thread context"},
        )

    async def test_task_preloads_relevant_registered_harness_tools(self):
        agent = SimpleNamespace(
            _agent=SimpleNamespace(
                tools=[
                    SimpleNamespace(name="harness_list_executions"),
                    SimpleNamespace(name="harness_diagnose"),
                    SimpleNamespace(name="harness_search_pipelines"),
                    SimpleNamespace(name="repository_search"),
                ]
            )
        )
        state = {}
        selected = _preload_task_provider_tools(
            agent,
            "deployment",
            state,
            {"harness"},
            "Establish deployment/version chronology",
        )
        self.assertEqual(
            selected,
            {"harness_list_executions", "harness_diagnose", "harness_search_pipelines"},
        )
        self.assertEqual(state["_mcp_tool_selection"]["deployment"], selected)

    async def test_launchdarkly_tools_under_harness_namespace_do_not_evict_history_reader(
        self,
    ):
        names = [
            "harness_describe",
            "harness_diagnose",
            "harness_get",
            "harness_list",
            "harness_launchdarkly_get_context_instances",
            "harness_launchdarkly_get_doc",
            "harness_launchdarkly_get_environment",
        ]
        agent = SimpleNamespace(
            _agent=SimpleNamespace(tools=[SimpleNamespace(name=name) for name in names])
        )
        selected = _preload_task_provider_tools(
            agent,
            "deployment",
            {},
            {"harness"},
            "Find deployment history and rollout dates",
        )
        self.assertIn("harness_list", selected)
        self.assertNotIn("harness_launchdarkly_get_context_instances", selected)
        self.assertNotIn("harness_launchdarkly_get_doc", selected)
        self.assertNotIn("harness_launchdarkly_get_environment", selected)

    async def test_chronology_task_gets_harness_instruction_and_preloaded_schema(self):
        ctx = self.context()

        class DeploymentAgent:
            _agent = SimpleNamespace(
                tools=[
                    SimpleNamespace(name="harness_list_executions"),
                    SimpleNamespace(name="harness_diagnose"),
                ]
            )

            async def run_in_event_loop(self, task_ctx, *, active_agents=None):
                self_check = task_ctx.query
                self_outer = ctx.request_state["_mcp_tool_selection"]["deployment"]
                self_outer = sorted(self_outer)
                assert (
                    "Use Harness for the requested deployment history/provenance"
                    in self_check
                )
                assert (
                    "shared evidence excerpts include successful context" in self_check
                )
                assert "harness_list_executions" in self_outer
                task_ctx.tool_calls_log.append(
                    {
                        "tool": "harness_diagnose",
                        "input": {"execution_id": "exec-1"},
                        "output": "deployment history",
                    }
                )
                return "Harness history checked"

        result = await _execute_plan(
            ctx,
            TaskPlan(
                (
                    AgentTask(
                        "d", "deployment", "Establish deployment/version chronology"
                    ),
                )
            ),
            agents={"deployment": DeploymentAgent()},
            config=SimpleNamespace(
                core_max_parallel_agents=1, collaboration_max_rounds=0
            ),
        )
        self.assertIn("Harness history checked", result)
        self.assertFalse(
            any(
                item.get("event") == "planned_task_evidence_retry"
                for item in ctx.request_state["trace"]
            )
        )

    async def test_redirect_does_not_retry_superseded_provider(self):
        ctx = self.context()
        calls = []

        async def investigate(*_):
            calls.append(True)
            ctx.request_state["_core_peer_guidance"] = {
                "d": {"next_check": "Review the configuration file"}
            }
            return "Configuration reviewed"

        result = await _execute_plan(
            ctx,
            TaskPlan(
                (AgentTask("d", "deployment", "Check Harness deployment history"),)
            ),
            agents={"deployment": fake_agent(investigate)},
            config=SimpleNamespace(
                core_max_parallel_agents=1, collaboration_max_rounds=0
            ),
        )
        self.assertIn("Configuration reviewed", result)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("Required source evidence was not obtained", result)

    async def test_failed_required_provider_is_reported_without_repeating_the_read(
        self,
    ):
        ctx = self.context()
        calls = []

        class DeploymentAgent:
            _agent = SimpleNamespace(
                tools=[SimpleNamespace(name="harness_list_executions")]
            )

            async def run_in_event_loop(self, task_ctx, *, active_agents=None):
                calls.append(task_ctx)
                task_ctx.tool_calls_log.append(
                    {
                        "tool": "local_harness_list_executions",
                        "output": "Error: Harness API TLS certificate verification failed.",
                    }
                )
                return "Harness history remains unavailable due to TLS verification failure."

        result = await _execute_plan(
            ctx,
            TaskPlan((AgentTask("d", "deployment", "Check deployment history"),)),
            agents={"deployment": DeploymentAgent()},
            config=SimpleNamespace(
                core_max_parallel_agents=1, collaboration_max_rounds=0
            ),
        )

        self.assertEqual(len(calls), 1)
        self.assertIn("remains unavailable", result)
        self.assertTrue(
            any(
                item.get("event") == "planned_task_evidence_unavailable"
                and item.get("providers") == ["harness"]
                for item in ctx.request_state["trace"]
            )
        )
        self.assertFalse(
            any(
                item.get("event") == "planned_task_evidence_retry"
                for item in ctx.request_state["trace"]
            )
        )

    async def test_independent_agents_overlap_and_dependency_waits_and_receives_findings(
        self,
    ):
        auth_started, deployment_started, ld_started = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        finished, inputs = [], {}

        async def auth(ctx, args):
            auth_started.set()
            await asyncio.wait_for(deployment_started.wait(), 1)
            ctx.context.tool_calls_log.append(
                {"tool": "repository_read_files", "input": {}, "output": "flag key"}
            )
            finished.append("auth")
            return '{"draft":"Use flag enrichment-config with platform context"}'

        async def deployment(ctx, args):
            deployment_started.set()
            await asyncio.wait_for(auth_started.wait(), 1)
            await asyncio.wait_for(ld_started.wait(), 1)
            finished.append("deployment")
            return '{"draft":"PP image verified"}'

        async def ld(ctx, args):
            self.assertIn("auth", finished)
            ld_started.set()
            inputs.update(json.loads(args))
            return '{"draft":"Flag targets the platform"}'

        agents = {
            name: fake_agent(invoke)
            for name, invoke in [
                ("auth_services", auth),
                ("deployment", deployment),
                ("launchdarkly", ld),
            ]
        }
        plan = TaskPlan(
            (
                AgentTask("a", "auth_services", "Find config key"),
                AgentTask("d", "deployment", "Find PP deployment"),
                AgentTask("l", "launchdarkly", "Check targeting", ("a",)),
            )
        )
        ctx = self.context()
        result = await asyncio.wait_for(
            _execute_plan(
                ctx,
                plan,
                agents=agents,
                config=SimpleNamespace(
                    core_max_parallel_agents=2, collaboration_max_rounds=0
                ),
            ),
            2,
        )
        self.assertIn("Use flag enrichment-config", inputs["input"])
        self.assertIn("repository_read_files", json.dumps(inputs["evidence"]))
        self.assertIn("PP image verified", result)
        self.assertIn("Flag targets the platform", result)
        self.assertEqual(ctx.request_state.get("collaboration_rounds_used", 0), 0)
        self.assertFalse(ctx.request_state["_active_agent_roles"])
        self.assertNotIn("_planned_agent_roles", ctx.request_state)

    async def test_scheduler_runs_agent_directly_with_shared_context(self):
        ctx = self.context()
        agent = ServiceAgent.__new__(ServiceAgent)
        agent.config = Config(databases=[], api_port=8080)
        agent._agent_key = "auth_services"
        agent._agent = Agent(name="auth_services")

        async def sdk_run(_agent, _input, **kwargs):
            wrapped = kwargs["context"]
            run = wrapped.context if hasattr(wrapped, "context") else wrapped
            self.assertIs(run.request_state, ctx.request_state)
            self.assertIs(run.tool_calls_log, ctx.tool_calls_log)
            self.assertEqual(run.active_agents, ("core", "auth_services"))
            self.assertIn("Original user query", _input)
            return SimpleNamespace(final_output='{"draft":"SDK findings"}')

        with patch("agents.Runner.run", new=AsyncMock(side_effect=sdk_run)) as runner:
            result = await _execute_plan(
                ctx,
                TaskPlan((AgentTask("a", "auth_services", "Check the code"),)),
                agents={"auth_services": agent},
                config=SimpleNamespace(
                    core_max_parallel_agents=2, collaboration_max_rounds=3
                ),
            )
        runner.assert_awaited_once()
        self.assertIn("SDK findings", result)
        self.assertFalse(ctx.request_state["_active_agent_roles"])

    async def test_concurrent_tasks_cannot_satisfy_each_others_checks(self):
        ctx = self.context()
        deployment_started = asyncio.Event()
        peer_finished = asyncio.Event()
        attempts = []

        async def deployment(wrapper, args):
            attempts.append(args)
            deployment_started.set()
            await peer_finished.wait()
            if len(attempts) == 2:
                wrapper.context.tool_calls_log.append(
                    {"tool": "eks_filter_resources", "output": "live image"}
                )
                wrapper.context.tool_calls_log.append(
                    {"tool": "eks_filter_resources", "output": "Error: Secret excluded"}
                )
            return "deployment result"

        async def peer(wrapper, args):
            await deployment_started.wait()
            wrapper.context.tool_calls_log.append(
                {"tool": "eks_filter_resources", "output": "other workload"}
            )
            peer_finished.set()
            return "other result"

        await _execute_plan(
            ctx,
            TaskPlan(
                (
                    AgentTask("d", "deployment", "Inspect live workload"),
                    AgentTask("p", "pcomp", "Inspect config"),
                )
            ),
            agents={"deployment": fake_agent(deployment), "pcomp": fake_agent(peer)},
            config=SimpleNamespace(
                core_max_parallel_agents=2, collaboration_max_rounds=0
            ),
        )
        self.assertEqual(len(attempts), 2)
        self.assertEqual(
            [call["task_id"] for call in ctx.tool_calls_log], ["p", "d", "d"]
        )

    async def test_concurrency_cap_is_enforced(self):
        running, peak = 0, 0

        async def invoke(ctx, args):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0)
            running -= 1
            return "finding"

        roles = ("auth_services", "deployment", "launchdarkly")
        plan = TaskPlan(
            tuple(
                AgentTask(str(i), role, "Focused question")
                for i, role in enumerate(roles)
            )
        )
        await _execute_plan(
            self.context(),
            plan,
            agents={role: fake_agent(invoke) for role in roles},
            config=SimpleNamespace(
                core_max_parallel_agents=1, collaboration_max_rounds=3
            ),
        )
        self.assertEqual(peak, 1)

    async def test_peer_cannot_reenter_active_or_future_planned_agent(self):
        future = Mock()
        ctx = self.context()

        async def auth(tool_ctx, args):
            delegate = guarded_delegation(
                SimpleNamespace(name="delegate_to_launchdarkly", on_invoke_tool=future),
                target="launchdarkly",
                maximum=3,
            )
            result = await delegate.on_invoke_tool(
                tool_ctx, '{"input":"Check config before my task finishes"}'
            )
            self.assertIn("scheduled task", result)
            return "code findings"

        async def ld(tool_ctx, args):
            return "targeting findings"

        plan = TaskPlan(
            (
                AgentTask("a", "auth_services", "Find key"),
                AgentTask("l", "launchdarkly", "Check flag", ("a",)),
            )
        )
        await _execute_plan(
            ctx,
            plan,
            agents={"auth_services": fake_agent(auth), "launchdarkly": fake_agent(ld)},
            config=SimpleNamespace(
                core_max_parallel_agents=2, collaboration_max_rounds=3
            ),
        )
        future.assert_not_called()

    async def test_exhausted_budget_skips_pending_model_runs(self):
        invoke = Mock()
        ctx = self.context()
        ctx.request_state["_research_budget_exhausted"] = True
        plan = TaskPlan((AgentTask("a", "auth_services", "Check code"),))
        result = await _execute_plan(
            ctx,
            plan,
            agents={"auth_services": fake_agent(invoke)},
            config=SimpleNamespace(
                core_max_parallel_agents=2, collaboration_max_rounds=3
            ),
        )
        self.assertIn("budget was reached", result)
        invoke.assert_not_called()
        self.assertFalse(ctx.request_state["_active_agent_roles"])

    async def test_one_failed_task_preserves_other_findings_and_releases_roles(self):
        async def failure(ctx, args):
            raise RuntimeError("failed provider")

        async def success(ctx, args):
            return '{"draft":"Verified deployment abc123"}'

        ctx = self.context()
        plan = TaskPlan(
            (
                AgentTask("a", "auth_services", "Check behavior"),
                AgentTask("d", "deployment", "Check image"),
            )
        )
        result = await _execute_plan(
            ctx,
            plan,
            agents={
                "auth_services": fake_agent(failure),
                "deployment": fake_agent(success),
            },
            config=SimpleNamespace(
                core_max_parallel_agents=2, collaboration_max_rounds=3
            ),
        )
        self.assertIn("Verified deployment abc123", result)
        self.assertIn("auth_services task interrupted", result)
        self.assertFalse(ctx.request_state["_active_agent_roles"])
        self.assertNotIn("_planned_agent_roles", ctx.request_state)


def test_progress_check_in_uses_plan_and_peer_evidence():
    core = ServiceAgent.__new__(ServiceAgent)
    core._agent = Agent(name="core", tools=[])
    ctx = AgentContext("When did default traffic change?", "core")
    ctx.tool_calls_log.append({"tool": "metric_query", "output": "RSS rose on Nov 2"})
    plan = TaskPlan((AgentTask("t1", "deployment", "Identify the rollout"),))
    review = core.progress_review_tool(ctx, plan)
    result = "FINISH with the canary result and its scope."
    token = planned_task_id.set("t1")
    try:
        with patch(
            "src.agents.service_agent.run_agent_in_event_loop",
            new_callable=AsyncMock,
            return_value=result,
        ) as run:
            direction = asyncio.run(
                review.on_invoke_tool(
                    ToolContext(
                        context=ctx,
                        tool_name=review.name,
                        tool_call_id="check-1",
                        tool_arguments="{}",
                    ),
                    json.dumps(
                        {
                            "finding": "Only a canary ran",
                            "proposed_next_check": "Trace commits",
                        }
                    ),
                )
            )
    finally:
        planned_task_id.reset(token)
    assert direction == result
    prompt = run.call_args.args[1]
    assert all(
        text in prompt
        for text in (
            ctx.query,
            "Identify the rollout",
            "RSS rose on Nov 2",
            "Trace commits",
        )
    )
    assert ctx.request_state["_core_finished_checks"] == {"t1"}
    assert ctx.request_state["trace"][-1]["event"] == "core_progress_review"


def test_core_can_steer_a_running_peer_after_agreeing_on_evidence():
    from agents.run_config import ModelInputData
    from src.llm.evidence_compaction import compact_model_input

    core = ServiceAgent.__new__(ServiceAgent)
    core._agent = Agent(name="core", tools=[])
    ctx = AgentContext("Did memory change after the rollout?", "core")
    ctx.request_state["_shared_findings"] = {
        "items": {
            "rollout": {
                "id": "rollout",
                "status": "supported",
                "finding": "Default completed Nov 2",
            },
            "guess": {"id": "guess", "status": "open", "finding": "Unconfirmed date"},
        }
    }
    plan = TaskPlan(
        (
            AgentTask("a", "deployment", "Find rollout"),
            AgentTask("b", "coralogix", "Measure RSS"),
        )
    )
    review = core.progress_review_tool(ctx, plan)
    tool_ctx = ToolContext(
        context=ctx, tool_name=review.name, tool_call_id="check", tool_arguments="{}"
    )

    async def reviewer(agent, *args, **kwargs):
        steer = next(tool for tool in agent.tools if tool.name == "steer_teammate")
        for key, direction in (
            ("guess", "Unconfirmed date"),
            ("rollout", "Superseded comparison"),
            ("rollout", "Compare RSS across the default stage"),
        ):
            await steer.on_invoke_tool(
                tool_ctx,
                json.dumps(
                    {
                        "target_task": "b",
                        "finding_id": key,
                        "next_check": direction,
                    }
                ),
            )
        return "Finish recording the rollout."

    token = planned_task_id.set("a")
    try:
        with patch(
            "src.agents.service_agent.run_agent_in_event_loop", side_effect=reviewer
        ):
            asyncio.run(
                review.on_invoke_tool(
                    tool_ctx,
                    json.dumps(
                        {
                            "finding": "Default completed",
                            "proposed_next_check": "finish",
                        }
                    ),
                )
            )
        data = SimpleNamespace(
            context=ctx,
            agent=Agent(name="coralogix"),
            model_data=ModelInputData(input=[], instructions="original"),
        )
        assert compact_model_input(data) is data.model_data
        planned_task_id.set("b")
        result = compact_model_input(data)
        assert result.instructions == "original"
        runtime_context = result.input[-1]
        assert runtime_context["role"] == "system"
        assert "Default completed Nov 2" in runtime_context["content"]
        assert "Compare RSS across the default stage" in runtime_context["content"]
        assert "Unconfirmed date" not in runtime_context["content"]
        assert "Superseded comparison" not in runtime_context["content"]
        compact_model_input(data)
        trace = ctx.request_state["trace"]
        assert sum(e["event"] == "core_direction_delivered" for e in trace) == 1
    finally:
        planned_task_id.reset(token)


def test_first_supported_publication_reaches_core_once_while_peer_is_active():
    from agents import function_tool

    @function_tool
    async def update_shared_findings() -> str:
        """Publish the fixture finding."""
        return '{"updated_findings":["event"]}'

    agent = ServiceAgent.__new__(ServiceAgent)
    agent._agent_key = "deployment"
    agent._agent = Agent(name="deployment", tools=[update_shared_findings])
    review = SimpleNamespace(
        on_invoke_tool=AsyncMock(return_value="Compare both sides")
    )
    ctx = AgentContext("Did memory rise?", "deployment", progress_review_tool=review)
    item = {
        "id": "event",
        "status": "supported",
        "updated_by": "deployment",
        "finding": "Full rollout completed",
        "evidence_tools": ["history"],
    }
    ctx.request_state["_shared_findings"] = {"items": {"event": item}}
    tool = agent._planned_tools(ctx)[0]
    context = ToolContext(
        context=ctx, tool_name=tool.name, tool_call_id="write", tool_arguments="{}"
    )
    token = planned_task_id.set("history")
    try:
        asyncio.run(tool.on_invoke_tool(context, "{}"))
        review.on_invoke_tool.assert_not_awaited()
        ctx.request_state["_active_agent_roles"] = {"deployment", "coralogix"}
        item["status"] = "open"
        asyncio.run(tool.on_invoke_tool(context, "{}"))
        review.on_invoke_tool.assert_not_awaited()
        item["status"] = "supported"
        assert "Compare both sides" in asyncio.run(tool.on_invoke_tool(context, "{}"))
        asyncio.run(tool.on_invoke_tool(context, "{}"))
        review.on_invoke_tool.assert_awaited_once()
    finally:
        planned_task_id.reset(token)
