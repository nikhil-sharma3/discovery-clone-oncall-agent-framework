import asyncio
import json
import unittest
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

from agents.exceptions import MaxTurnsExceeded
from agents.tool_context import ToolContext

from agents import Agent, set_tracing_disabled
from src.agents.agent_context import AgentContext
from src.agents.collaboration import (
    evidence_fingerprint,
    guarded_delegation,
    shared_evidence,
)
from src.agents.service_agent import ServiceAgent
from src.agents.verification_agent import VerificationAgent
from src.agents.verification_runtime import parse_verdict
from src.config import Config
from src.llm.agent_runtime import run_agent_in_event_loop
from src.llm.run_context import AgentRunContext
from tests.config_support import settings_env


def tool(invoke, target="pcomp", maximum=3):
    return guarded_delegation(
        SimpleNamespace(name="delegate_to_" + target, on_invoke_tool=invoke),
        target=target,
        maximum=maximum,
    )


def context():
    return ToolContext(
        AgentRunContext(request_state={"query": "original question"}),
        tool_name="delegate",
        tool_call_id="test",
        tool_arguments="{}",
    )


def evidence(output="image:v1"):
    return {
        "tool": "eks_filter_resources",
        "input": {"kind": "Deployment"},
        "output": output,
    }


class DelegationTests(unittest.IsolatedAsyncioTestCase):
    async def test_branch_review_reuses_denial_and_core_can_delegate_directly(self):
        ctx = context()
        ctx.context.active_agents = ("core", "deployment")
        review = AsyncMock(return_value="Resolve the rollout first.")
        invoke = AsyncMock(return_value="source finding")
        delegate = guarded_delegation(
            SimpleNamespace(name="delegate_to_pcomp", on_invoke_tool=invoke),
            target="pcomp",
            maximum=3,
            review_delegation=review,
        )
        question = '{"input":"Compare the two commits"}'
        first = await delegate.on_invoke_tool(ctx, question)
        self.assertEqual(first, "source finding")
        review.assert_not_awaited()
        invoke.assert_awaited_once()
        second = await delegate.on_invoke_tool(ctx, question)
        self.assertIn("already delegated with unchanged evidence", second)
        self.assertIn("source finding", second)
        invoke.assert_awaited_once()

    async def test_task_learning_search_runs_before_agent_work(self):
        ctx = context()
        captured = {}

        async def investigate(_ctx, arguments_json):
            captured.update(json.loads(arguments_json))
            return "task finding"

        def search(role, question, state):
            self.assertEqual(role, "deployment")
            self.assertEqual(question, "Check binder deployment stages")
            self.assertIs(state, ctx.context.request_state)
            return "## Harness history pattern\nUse bounded pagination."

        delegate = guarded_delegation(
            SimpleNamespace(name="delegate_to_deployment", on_invoke_tool=investigate),
            target="deployment",
            maximum=3,
            learning_search=search,
        )

        await delegate.on_invoke_tool(
            ctx, json.dumps({"input": "Check binder deployment stages"})
        )

        self.assertIn(
            "Relevant approved learnings found for this task", captured["input"]
        )
        self.assertIn("Use bounded pagination.", captured["input"])

    async def test_differently_worded_back_delegation_to_root_is_blocked(self):
        ctx = context()
        ctx.context.active_agents = ("auth_services",)
        ctx.context.request_state["_active_agent_roles"] = {"auth_services"}
        auth = AsyncMock(return_value="must not run")

        async def deployment(nested_ctx, arguments):
            return await tool(auth, target="auth_services").on_invoke_tool(
                nested_ctx, '{"input":"A completely different auth question"}'
            )

        result = await tool(deployment, target="deployment").on_invoke_tool(
            ctx, '{"input":"Check deployment"}'
        )
        self.assertIn("already investigating", result)
        auth.assert_not_awaited()
        self.assertEqual(ctx.context.request_state["collaboration_rounds_used"], 1)
        self.assertEqual(
            ctx.context.request_state["_active_agent_roles"], {"auth_services"}
        )

    async def test_parallel_different_questions_do_not_start_same_agent_twice(self):
        ctx = context()

        async def investigate(*args):
            await asyncio.sleep(0)
            return "finding"

        invoke = AsyncMock(side_effect=investigate)
        delegate = tool(invoke, target="deployment")
        results = await asyncio.gather(
            *[
                delegate.on_invoke_tool(ctx, json.dumps({"input": question}))
                for question in ("Check image", "Check pods")
            ]
        )
        self.assertEqual(invoke.await_count, 1)
        self.assertTrue(any("already investigating" in result for result in results))
        self.assertFalse(ctx.context.request_state["_active_agent_roles"])

    async def test_parent_in_progress_evidence_and_scope_are_forwarded(self):
        ctx = context()
        ctx.context.tool_calls_log.append(evidence("live image:abc123"))
        ctx.context.request_state["_runtime_scope"] = {"environment": "QA"}
        ctx.context.request_state["_shared_findings"] = {
            "version": 1,
            "items": {
                "image": {
                    "id": "image",
                    "status": "supported",
                    "finding": "QA runs image abc123.",
                    "reasoning_chain": [
                        "EKS returned image abc123 for the QA workload"
                    ],
                    "evidence_tools": ["eks_filter_resources"],
                    "sources": [],
                    "updated_by": "deployment",
                }
            },
        }
        invoke = AsyncMock(return_value="finding")
        await tool(invoke).on_invoke_tool(ctx, '{"input":"Check this image"}')
        forwarded = json.loads(invoke.call_args.args[1])["input"]
        self.assertIn("live image:abc123", forwarded)
        self.assertIn("QA runs image abc123", forwarded)
        self.assertIn("eks_filter_resources", forwarded)
        self.assertIn('"environment": "QA"', forwarded)

    async def test_real_service_agent_tool_recovers_limit_with_partial_findings(self):
        set_tracing_disabled(True)
        service = ServiceAgent.__new__(ServiceAgent)
        service._agent = Agent(name="deployment", instructions="Check image.")
        service.config = Config(databases=[], api_port=8080, agent_max_turns=2)
        delegate = guarded_delegation(
            service.as_tool(
                tool_name="delegate_to_deployment", tool_description="Check image"
            ),
            target="deployment",
            maximum=3,
        )
        ctx = context()

        async def execute(*args, **kwargs):
            agent = args[0] if args else kwargs["starting_agent"]
            prompt = args[1] if args else kwargs["input"]
            if agent.tools == [] and kwargs["max_turns"] == 1:
                self.assertIn("image:abc123", prompt)
                return SimpleNamespace(
                    final_output="QA image is abc123; prod not checked."
                )
            nested = kwargs["context"]
            if hasattr(nested, "context"):
                nested = nested.context
            nested.tool_calls_log.append(evidence("image:abc123"))
            raise MaxTurnsExceeded("turn limit")

        with patch(
            "agents.run.Runner.run", new=AsyncMock(side_effect=execute)
        ) as runner:
            result = await delegate.on_invoke_tool(ctx, '{"input":"Check deployments"}')
        self.assertIn("QA image is abc123", result)
        self.assertIn("prod not checked", result)
        self.assertIn("Partial findings", result)
        self.assertEqual(runner.await_count, 2)
        self.assertFalse(ctx.context.request_state["_active_agent_roles"])

    async def test_failed_limit_recovery_keeps_evidence_instead_of_generic_error(self):
        set_tracing_disabled(True)
        service = ServiceAgent.__new__(ServiceAgent)
        service._agent = Agent(name="deployment", instructions="Check image.")
        service.config = Config(databases=[], api_port=8080, agent_max_turns=2)
        delegate = guarded_delegation(
            service.as_tool(
                tool_name="delegate_to_deployment", tool_description="Check image"
            ),
            target="deployment",
            maximum=3,
        )
        ctx = context()
        ctx.context.tool_calls_log.append(evidence("image:abc123"))
        with patch(
            "agents.run.Runner.run",
            new=AsyncMock(side_effect=MaxTurnsExceeded("limit")),
        ):
            result = await delegate.on_invoke_tool(ctx, '{"input":"Check deployments"}')
        self.assertIn("image:abc123", result)
        self.assertIn("not a completed conclusion", result)

    async def test_real_sdk_delegation_shares_state_but_isolates_audit(self):
        set_tracing_disabled(True)
        peer = Agent(name="deployment", instructions="Read deployment evidence.")
        delegate = guarded_delegation(
            peer.as_tool(
                tool_name="delegate_to_deployment",
                tool_description="Ask Deployment",
                max_turns=7,
            ),
            target="deployment",
            maximum=3,
        )
        ctx = context()
        ctx.context.audit_current_request = {"service": "agent:pcomp"}
        result = SimpleNamespace(final_output="image:v1", interruptions=[])
        with patch(
            "agents.run.Runner.run", new=AsyncMock(return_value=result)
        ) as runner:
            self.assertEqual(
                await delegate.on_invoke_tool(ctx, '{"input":"Which image?"}'),
                "image:v1",
            )
        nested = runner.call_args.kwargs["context"]
        if hasattr(nested, "context"):
            nested = nested.context
        self.assertIsNot(nested, ctx.context)
        self.assertIs(nested.request_state, ctx.context.request_state)
        self.assertIs(nested.tool_calls_log, ctx.context.tool_calls_log)
        self.assertIsNone(nested.audit_current_request)
        self.assertEqual(ctx.context.audit_current_request["service"], "agent:pcomp")
        self.assertEqual(runner.call_args.kwargs["max_turns"], 7)

    async def test_duplicate_question_reuses_result_without_spending_round(self):
        invoke = AsyncMock(return_value="PComp finding")
        delegate, ctx = tool(invoke), context()
        self.assertEqual(
            await delegate.on_invoke_tool(ctx, '{"input":"Which image?"}'),
            "PComp finding",
        )
        result = await delegate.on_invoke_tool(ctx, '{"input":" WHICH   IMAGE! "}')
        self.assertIn("unchanged evidence", result)
        self.assertIn("PComp finding", result)
        self.assertEqual(invoke.await_count, 1)
        self.assertEqual(ctx.context.request_state["collaboration_rounds_used"], 1)

    async def test_child_reads_do_not_enable_immediate_repeat_but_new_evidence_does(
        self,
    ):
        ctx = context()

        async def investigate(*args):
            ctx.context.tool_calls_log.append(evidence())
            return "finding"

        invoke = AsyncMock(side_effect=investigate)
        delegate = tool(invoke)
        args = '{"input":"Which image?"}'
        await delegate.on_invoke_tool(ctx, args)
        await delegate.on_invoke_tool(ctx, args)
        self.assertEqual(invoke.await_count, 1)
        ctx.context.tool_calls_log.append(evidence("image:v2"))
        await delegate.on_invoke_tool(ctx, args)
        self.assertEqual(invoke.await_count, 2)

    async def test_parallel_calls_share_one_hard_limit(self):
        async def investigate(*args):
            await asyncio.sleep(0)
            return "finding"

        invoke = AsyncMock(side_effect=investigate)
        ctx = context()
        delegates = [tool(invoke, target=str(i), maximum=2) for i in range(5)]
        results = await asyncio.gather(
            *[t.on_invoke_tool(ctx, '{"input":"focused task"}') for t in delegates]
        )
        self.assertEqual(invoke.await_count, 2)
        self.assertEqual(ctx.context.request_state["collaboration_rounds_used"], 2)
        self.assertEqual(sum("round limit" in r for r in results), 3)

    async def test_nested_duplicate_is_blocked_even_if_child_has_new_evidence(self):
        ctx = context()

        async def investigate(*args):
            ctx.context.tool_calls_log.append(evidence())
            return await delegate.on_invoke_tool(ctx, '{"input":"Which image?"}')

        delegate = tool(investigate)
        result = await delegate.on_invoke_tool(ctx, '{"input":"Which image?"}')
        self.assertIn("already investigating", result)
        self.assertEqual(ctx.context.request_state["collaboration_rounds_used"], 1)

    async def test_zero_budget_and_request_isolation(self):
        invoke = AsyncMock(return_value="finding")
        disabled = tool(invoke, maximum=0)
        self.assertIn(
            "round limit", await disabled.on_invoke_tool(context(), '{"input":"task"}')
        )
        invoke.assert_not_awaited()
        delegate = tool(invoke, maximum=1)
        for ctx in (context(), context()):
            self.assertEqual(
                await delegate.on_invoke_tool(ctx, '{"input":"task"}'), "finding"
            )
        self.assertEqual(invoke.await_count, 2)

    async def test_core_collation_can_delegate_after_shared_round_budget(self):
        invoke = AsyncMock(return_value="new evidence")
        ctx = context()
        ctx.context.request_state.update(
            {"_core_collating": True, "collaboration_rounds_used": 3}
        )
        delegate = tool(invoke, maximum=3)
        result = await delegate.on_invoke_tool(
            ctx, '{"input":"Resolve the remaining scope"}'
        )
        self.assertEqual(result, "new evidence")
        invoke.assert_awaited_once()
        self.assertEqual(ctx.context.request_state["collaboration_rounds_used"], 3)

    async def test_shared_findings_reach_another_agent(self):
        ctx = context()
        ctx.context.tool_calls_log.extend(
            [
                {
                    "tool": "github_get_file",
                    "input": {"path": "auth/token_config.py"},
                    "output": "auth token configuration",
                },
                {
                    "tool": "eks_filter_resources",
                    "input": {"cluster_name": "prod-deployment"},
                    "output": "deployment workload is ready",
                },
            ]
        )
        await tool(
            AsyncMock(return_value="Auth evidence"), target="auth_services"
        ).on_invoke_tool(ctx, '{"input":"check auth"}')
        invoke = AsyncMock(return_value="Deployment evidence")
        await tool(invoke, target="deployment").on_invoke_tool(
            ctx, '{"input":"check deployment"}'
        )
        forwarded = json.loads(invoke.call_args.args[1])["input"]
        self.assertIn("Auth evidence", forwarded)
        self.assertIn("original question", forwarded)
        self.assertIn("eks_filter_resources", forwarded)
        self.assertNotIn("github_get_file", forwarded)


class CollaborationDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_root_role_is_registered_during_sdk_run_and_released_on_error(self):
        state = {}

        async def execute(*args, **kwargs):
            self.assertIn("auth_services", state["_active_agent_roles"])
            self.assertEqual(kwargs["context"].active_agents, ("auth_services",))
            raise MaxTurnsExceeded("limit")

        with (
            patch(
                "src.llm.agent_runtime.Runner.run", new=AsyncMock(side_effect=execute)
            ),
            self.assertRaises(MaxTurnsExceeded),
        ):
            await run_agent_in_event_loop(
                Agent(name="auth_services"), "question", request_state=state
            )
        self.assertFalse(state["_active_agent_roles"])

    def test_evidence_packet_is_bounded_and_keeps_multiple_providers(self):
        calls = [
            {
                "tool": "repository_read_files",
                "input": {"repo": "auth"},
                "output": "code" * 10000,
            },
            {
                "tool": "ld_get_flag",
                "input": {"environment": "qa"},
                "output": "QA enabled",
            },
        ]
        packet = shared_evidence(calls)
        self.assertIn("QA enabled", packet)
        self.assertIn("repository_read_files", packet)
        self.assertLess(len(packet), 14_100)

    def test_evidence_packet_includes_cached_evidence_reader_slices(self):
        packet = shared_evidence(
            [
                {
                    "tool": "read_investigation_evidence",
                    "input": {
                        "evidence_id": "harness-page-1",
                        "pattern": "planExecutionId",
                        "offset": 0,
                    },
                    "output": json.dumps(
                        {
                            "evidence_id": "harness-page-1",
                            "offset": 0,
                            "next_offset": 480,
                            "content": "execution planExecutionId=run-123 deployment succeeded",
                        }
                    ),
                }
            ]
        )
        self.assertIn("read_investigation_evidence", packet)
        self.assertIn("run-123", packet)
        self.assertIn("next offset: 480", packet)

    def verifier(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        return verifier

    def test_confidence_does_not_control_stopping(self):
        ctx = AgentContext(query="image?", agent_role="pcomp")
        verifier = self.verifier()
        with patch.object(
            verifier,
            "_run_critic",
            return_value={
                "is_correct": True,
                "status": "complete",
                "confidence": 0.01,
                "issues": [],
                "next_investigations": [],
            },
        ):
            self.assertEqual(verifier.verify(ctx, "image:v1"), "image:v1")
        self.assertNotIn("collaboration_rounds_used", ctx.request_state)
        with patch.object(
            verifier,
            "_run_critic",
            return_value={
                "is_correct": False,
                "status": "continue",
                "confidence": 1.0,
                "issues": ["image not read"],
                "next_investigations": ["Read EKS deployment"],
            },
        ):
            self.assertIsNone(verifier.verify(ctx, "unknown"))
        self.assertEqual(ctx.request_state["collaboration_rounds_used"], 1)

    def test_blocker_stops_immediately_with_explanation(self):
        ctx = AgentContext(query="config?", agent_role="layout_service")
        verifier = self.verifier()
        with patch.object(
            verifier,
            "_run_critic",
            return_value={
                "is_correct": True,
                "status": "blocked",
                "blocker": "Layout API credentials are unavailable.",
                "issues": [],
                "next_investigations": ["Retry the API"],
            },
        ):
            answer = verifier.verify(ctx, "Supported code finding.")
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertIn("Supported code finding.", answer)
        self.assertIn("Layout API credentials", answer)
        self.assertEqual(ctx.verifications[-1]["stop_reason"], "blocked")
        self.assertNotIn("collaboration_rounds_used", ctx.request_state)

    def test_repeated_followup_with_unchanged_evidence_stops(self):
        ctx = AgentContext(query="image?", agent_role="pcomp")
        verifier = self.verifier()
        with patch.object(
            verifier,
            "_run_critic",
            side_effect=lambda *a: {
                "is_correct": False,
                "status": "continue",
                "issues": ["Missing image"],
                "next_investigations": ["Read EKS Deployment"],
            },
        ):
            self.assertIsNone(verifier.verify(ctx, "partial"))
            answer = verifier.verify(ctx, "partial")
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertIn("unchanged evidence", answer)
        self.assertEqual(ctx.request_state["collaboration_rounds_used"], 1)

    def test_delegation_and_verification_use_same_budget(self):
        ctx = AgentContext(
            query="image?",
            agent_role="pcomp",
            request_state={"collaboration_rounds_used": 3},
        )
        verifier = self.verifier()
        with patch.object(
            verifier,
            "_run_critic",
            return_value={
                "is_correct": False,
                "status": "continue",
                "issues": ["Missing image"],
                "next_investigations": ["Read EKS Deployment"],
            },
        ) as critic:
            answer = verifier.verify(ctx, "partial")
        self.assertEqual(critic.call_args.args[-1], 0)
        self.assertIsNotNone(answer)
        assert answer is not None
        self.assertIn("round limit", answer)

    def test_duplicate_reads_and_delegation_are_not_new_evidence(self):
        calls = [evidence()]
        before = evidence_fingerprint(calls)
        calls += [
            evidence(),
            {**evidence("cached marker"), "dedup": True},
            {"tool": "delegate_to_auth_services", "output": "finding"},
            {"tool": "get_current_time", "output": "later"},
        ]
        self.assertEqual(before, evidence_fingerprint(calls))

    def test_malformed_verdict_never_completes_an_investigation(self):
        self.assertFalse(parse_verdict("{}")["is_correct"])
        self.assertEqual(parse_verdict("bad output")["status"], "blocked")

    def test_core_collates_with_its_registered_tools(self):
        core = ServiceAgent.__new__(ServiceAgent)
        core.config = Config(databases=[], api_port=8080, agent_max_turns=6)
        core._agent_key = "core"
        core._agent = Agent(
            name="core", tools=cast(list, ["repository_search", "eks_list_clusters"])
        )
        ctx = AgentContext(
            query="question",
            agent_role="pcomp",
            request_state={
                "_investigations": {
                    "coralogix": {
                        "checks": [
                            {
                                "id": "memory-trend",
                                "status": "checked",
                                "finding": "Memory rose in most SGP cells before the rollout.",
                            }
                        ]
                    },
                    "core": {
                        "checks": [{"id": "trend", "status": "open", "finding": ""}]
                    },
                }
            },
        )
        with patch(
            "src.agents.service_agent.run_agent", return_value='{"draft":"collated"}'
        ) as run:
            self.assertEqual(core.collate(ctx, "team finding"), "collated")
        self.assertEqual(
            run.call_args.args[0].tools, ["repository_search", "eks_list_clusters"]
        )
        self.assertEqual(run.call_args.kwargs["max_turns"], 6)
        collation_prompt = run.call_args.args[1]
        self.assertLess(
            collation_prompt.index("Completed findings from this investigation"),
            collation_prompt.index("Evidence gathered so far"),
        )
        self.assertIn(
            "Memory rose in most SGP cells before the rollout.", collation_prompt
        )

    def test_collaboration_config_accepts_current_setting(self):
        for values, expected in [
            ({}, 3),
            ({"COLLABORATION_MAX_ROUNDS": "5"}, 5),
            ({"COLLABORATION_MAX_ROUNDS": "0"}, 0),
            ({"COLLABORATION_MAX_ROUNDS": "8"}, 8),
        ]:
            with settings_env(values, clear=True):
                self.assertEqual(Config.load().collaboration_max_rounds, expected)
