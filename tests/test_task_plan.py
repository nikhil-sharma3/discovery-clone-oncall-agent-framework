import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agents import Agent

from src.agents.agent_context import AgentContext
from src.agents.agent_router import AgentRouter
from src.agents.agent_routing_config import ROUTING_PROMPT
from src.agents.collaboration import guarded_delegation
from src.agents.service_agent import ServiceAgent
from src.agents.task_plan import AgentTask, TaskPlan, _execute_plan, parse_plan
from src.config import Config


def entry(name='t1', agent='auth_services', task='Inspect the relevant code', depends=None):
    return dict(id=name, agent=agent, task=task, depends_on=depends or [])


def fake_agent(invoke):
    def as_tool(**kwargs):
        return SimpleNamespace(name=kwargs['tool_name'], on_invoke_tool=invoke)
    return SimpleNamespace(as_tool=as_tool, _parse_draft=ServiceAgent._parse_draft)


class PlannerTests(unittest.TestCase):
    def router(self, response):
        router = AgentRouter.__new__(AgentRouter)
        router._config = Config(databases=[], api_port=8080)
        router._team = SimpleNamespace(router_tools=Mock(return_value=["documentation reader"]))
        builder = patch("src.agents.agent_router.build_agent", return_value=SimpleNamespace())
        runtime = patch("src.agents.agent_router.run_agent", return_value=json.dumps(response))
        router.builder = builder.start()
        router.runtime = runtime.start()
        self.addCleanup(builder.stop)
        self.addCleanup(runtime.stop)
        return router

    def test_full_thread_and_architecture_reach_planner_even_with_explicit_service_keywords(self):
        router = self.router({'tasks': [entry()]})
        query = 'Earlier: the auth deployment is healthy in PP.\n## Current question\nWhy is enrichment missing?'
        ctx = AgentContext(query=query, agent_role='core')
        self.assertEqual(router.plan(query, ctx=ctx).tasks[0].agent, 'auth_services')
        kwargs = router.builder.call_args.kwargs
        self.assertIn(query, router.runtime.call_args.args[1])
        self.assertIn('CORE architecture orientation', kwargs['instructions'])
        self.assertIn('depends_on', kwargs['instructions'])
        self.assertIn('launchdarkly', kwargs['instructions'])
        self.assertEqual(kwargs['tools'], ["documentation reader"])
        self.assertIs(router.runtime.call_args.kwargs['tool_calls_log'], ctx.tool_calls_log)
        self.assertIs(router.runtime.call_args.kwargs['request_state'], ctx.request_state)

    def test_router_keeps_source_limits_separate_from_investigation_limits(self):
        self.assertIn("Every substantive query", ROUTING_PROMPT)
        self.assertIn("Interpret user scope literally and narrowly", ROUTING_PROMPT)
        self.assertIn("does not prohibit reading the referenced parent attachment", ROUTING_PROMPT)
        self.assertIn("relevant code", ROUTING_PROMPT)
        self.assertIn("Do not turn a source restriction into an instruction to stop", ROUTING_PROMPT)
        self.assertIn("preserve the original goal", ROUTING_PROMPT)

    def test_invalid_plan_falls_back_to_one_core_investigation_without_retry(self):
        for response in (None, {'tasks': []}, {'tasks': [entry(agent='unknown')]},
                         {'tasks': [entry(depends=['t2']), entry('t2', 'launchdarkly')]}):
            with self.subTest(response=response):
                router = self.router(response)
                ctx = AgentContext(query='question', agent_role='core')
                self.assertEqual(router.plan('question', ctx=ctx).tasks[0].agent, 'core')
                router.runtime.assert_called_once()

    def test_forced_agent_skips_planning_but_still_returns_task_plan(self):
        router = self.router(None)
        ctx = AgentContext(query='question', agent_role='core')
        self.assertEqual(router.plan('question', 'pcomp', ctx=ctx).tasks[0].agent, 'pcomp')
        router.runtime.assert_not_called()

    def test_duplicate_agents_ids_and_oversized_plans_are_rejected(self):
        for tasks in ([entry(), entry('t2')], [entry(), entry(agent='deployment')],
                      [entry(task=' ')]):
            with self.assertRaises(ValueError):
                parse_plan({'tasks': tasks}, maximum=4)
        with self.assertRaises(ValueError):
            parse_plan({'tasks': [entry(), entry('t2', 'deployment')]}, maximum=1)


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def context(self):
        return AgentContext(query='Original user query and thread context', agent_role='core',
                            request_state={'query': 'Original user query and thread context'})

    async def test_independent_agents_overlap_and_dependency_waits_and_receives_findings(self):
        auth_started, deployment_started, ld_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        finished, inputs = [], {}

        async def auth(ctx, args):
            auth_started.set()
            await asyncio.wait_for(deployment_started.wait(), 1)
            ctx.context.tool_calls_log.append({'tool': 'repository_read_files', 'input': {}, 'output': 'flag key'})
            finished.append('auth')
            return '{"draft":"Use flag enrichment-config with platform context"}'

        async def deployment(ctx, args):
            deployment_started.set()
            await asyncio.wait_for(auth_started.wait(), 1)
            await asyncio.wait_for(ld_started.wait(), 1)
            finished.append('deployment')
            return '{"draft":"PP image verified"}'

        async def ld(ctx, args):
            self.assertIn('auth', finished)
            ld_started.set()
            inputs.update(json.loads(args))
            return '{"draft":"Flag targets the platform"}'

        agents = {name: fake_agent(invoke) for name, invoke in
                  [('auth_services', auth), ('deployment', deployment), ('launchdarkly', ld)]}
        plan = TaskPlan((AgentTask('a', 'auth_services', 'Find config key'),
                         AgentTask('d', 'deployment', 'Find PP deployment'),
                         AgentTask('l', 'launchdarkly', 'Check targeting', ('a',))))
        ctx = self.context()
        result = await asyncio.wait_for(
            _execute_plan(ctx, plan, agents=agents,
                          config=SimpleNamespace(router_max_parallel_agents=2, collaboration_max_rounds=0)), 2,
        )
        self.assertIn('Use flag enrichment-config', inputs['input'])
        self.assertIn('repository_read_files', inputs['input'])
        self.assertIn('PP image verified', result)
        self.assertIn('Flag targets the platform', result)
        self.assertEqual(ctx.request_state.get('collaboration_rounds_used', 0), 0)
        self.assertFalse(ctx.request_state['_active_agent_roles'])
        self.assertNotIn('_planned_agent_roles', ctx.request_state)

    async def test_scheduler_uses_real_sdk_agent_tool_with_shared_context(self):
        ctx = self.context()
        agent = ServiceAgent.__new__(ServiceAgent)
        agent.config = Config(databases=[], api_port=8080)
        agent._agent = Agent(name="auth_services")

        async def sdk_run(**kwargs):
            wrapped = kwargs["context"]
            run = wrapped.context if hasattr(wrapped, "context") else wrapped
            self.assertIs(run.request_state, ctx.request_state)
            self.assertIs(run.tool_calls_log, ctx.tool_calls_log)
            self.assertEqual(run.active_agents, ("auth_services",))
            self.assertIn("Original user query", kwargs["input"])
            return SimpleNamespace(final_output='{"draft":"SDK findings"}')

        with patch("agents.Runner.run", new=AsyncMock(side_effect=sdk_run)) as runner:
            result = await _execute_plan(
                ctx, TaskPlan((AgentTask("a", "auth_services", "Check the code"),)),
                agents={"auth_services": agent},
                config=SimpleNamespace(router_max_parallel_agents=2, collaboration_max_rounds=3),
            )
        runner.assert_awaited_once()
        self.assertIn("SDK findings", result)
        self.assertFalse(ctx.request_state["_active_agent_roles"])

    async def test_concurrency_cap_is_enforced(self):
        running, peak = 0, 0

        async def invoke(ctx, args):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0)
            running -= 1
            return 'finding'

        roles = ('auth_services', 'deployment', 'launchdarkly')
        plan = TaskPlan(tuple(AgentTask(str(i), role, 'Focused question') for i, role in enumerate(roles)))
        await _execute_plan(self.context(), plan, agents={role: fake_agent(invoke) for role in roles},
                            config=SimpleNamespace(router_max_parallel_agents=1, collaboration_max_rounds=3))
        self.assertEqual(peak, 1)

    async def test_peer_cannot_reenter_active_or_future_planned_agent(self):
        future = Mock()
        ctx = self.context()

        async def auth(tool_ctx, args):
            delegate = guarded_delegation(SimpleNamespace(name='delegate_to_launchdarkly', on_invoke_tool=future),
                                          target='launchdarkly', maximum=3)
            result = await delegate.on_invoke_tool(tool_ctx, '{"input":"Check config before my task finishes"}')
            self.assertIn('scheduled task', result)
            return 'code findings'

        async def ld(tool_ctx, args):
            return 'targeting findings'

        plan = TaskPlan((AgentTask('a', 'auth_services', 'Find key'),
                         AgentTask('l', 'launchdarkly', 'Check flag', ('a',))))
        await _execute_plan(ctx, plan, agents={'auth_services': fake_agent(auth), 'launchdarkly': fake_agent(ld)},
                            config=SimpleNamespace(router_max_parallel_agents=2, collaboration_max_rounds=3))
        future.assert_not_called()

    async def test_exhausted_budget_skips_pending_model_runs(self):
        invoke = Mock()
        ctx = self.context()
        ctx.request_state['_research_budget_exhausted'] = True
        plan = TaskPlan((AgentTask('a', 'auth_services', 'Check code'),))
        result = await _execute_plan(
            ctx, plan, agents={'auth_services': fake_agent(invoke)},
            config=SimpleNamespace(router_max_parallel_agents=2, collaboration_max_rounds=3),
        )
        self.assertIn('budget was reached', result)
        invoke.assert_not_called()
        self.assertFalse(ctx.request_state['_active_agent_roles'])

    async def test_one_failed_task_preserves_other_findings_and_releases_roles(self):
        async def failure(ctx, args):
            raise RuntimeError('failed provider')

        async def success(ctx, args):
            return '{"draft":"Verified deployment abc123"}'

        ctx = self.context()
        plan = TaskPlan((AgentTask('a', 'auth_services', 'Check behavior'),
                         AgentTask('d', 'deployment', 'Check image')))
        result = await _execute_plan(
            ctx, plan, agents={'auth_services': fake_agent(failure), 'deployment': fake_agent(success)},
            config=SimpleNamespace(router_max_parallel_agents=2, collaboration_max_rounds=3),
        )
        self.assertIn('Verified deployment abc123', result)
        self.assertIn('auth_services task interrupted', result)
        self.assertFalse(ctx.request_state['_active_agent_roles'])
        self.assertNotIn('_planned_agent_roles', ctx.request_state)
