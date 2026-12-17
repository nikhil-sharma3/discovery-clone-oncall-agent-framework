import asyncio
import json
import unittest
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

from agents import Agent

from agents.run_config import ModelInputData

from src.agents.agent_context import AgentContext
from src.agents.investigation import (
    completion_gap,
    completed_investigation_findings,
    create_investigation_tools,
)
from src.agents.orchestrator_agent import OrchestratorAgent
from src.agents.response_formatter import ResponseFormatter
from src.agents.shared_findings import (
    format_shared_findings,
    restore_shared_findings,
)
from src.agents.task_plan import single_task_plan
from src.agents.tool_selection import select_mcp_tool_names
from src.agents.verification_agent import VerificationAgent
from src.llm.evidence_compaction import compact_model_input, evidence_slice
from src.llm.investigation_budget import (
    InvestigationBudgetExceeded,
    check_investigation_budget,
    run_with_investigation_budget,
)
from src.llm.run_context import AgentRunContext, current_request_context


class CompletionTests(unittest.TestCase):
    def test_completed_findings_are_extracted_ahead_of_open_checks(self):
        state = {
            "_investigations": {
                "core": {"checks": [{"id": "trend", "status": "open", "finding": ""}]},
                "coralogix": {
                    "checks": [
                        {
                            "id": "memory-trend",
                            "status": "checked",
                            "finding": "Memory rose across most SGP cells by Nov 19–22.",
                        }
                    ]
                },
                "pcomp": {
                    "checks": [
                        {
                            "id": "image-revisions",
                            "status": "checked",
                            "finding": "Base workloads used 605e578; cells moved to 9cec2fb.",
                        }
                    ]
                },
            }
        }

        summary = completed_investigation_findings(state)

        self.assertIn("Memory rose across most SGP cells", summary)
        self.assertIn("Base workloads used 605e578", summary)
        self.assertNotIn("[core/trend]", summary)

    def test_query_wording_does_not_control_initial_schemas(self):
        names = [
            "repository_search",
            "github_search_code",
            "eks_filter_resources",
            "harness_get",
        ]
        self.assertEqual(
            select_mcp_tool_names("Explain config", names), {"repository_search"}
        )
        self.assertEqual(
            select_mcp_tool_names("Why is the deployment not running?", names),
            {"repository_search"},
        )

    def test_live_question_goes_to_semantic_verification_without_wording_override(self):
        ctx = AgentContext(
            query="Is the new client feature enabled?", agent_role="pcomp"
        )
        ctx.tool_calls_log.append(
            {"tool": "repository_read_files", "output": "enabled=false"}
        )
        self.assertIsNone(
            completion_gap(ctx)
        )  # Not a declaration that the draft is correct.
        ctx.request_state["_investigations"] = {
            "pcomp": {"question_type": "any task description", "checks": []}
        }
        self.assertIsNone(completion_gap(ctx))

    def test_behavior_explanations_do_not_require_unrelated_live_reads(self):
        for query in (
            "How does client enrichment work?",
            "Explain whether it is enabled in the code",
            "What config keys implement selective enrichment?",
        ):
            self.assertIsNone(
                completion_gap(AgentContext(query=query, agent_role="auth_services"))
            )

    def test_open_override_dependency_remains_a_gap_even_after_a_live_read(self):
        ctx = AgentContext(
            query="What is the current configuration?", agent_role="pcomp"
        )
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
        assert verdict is not None
        self.assertEqual(
            verdict["next_investigations"],
            ["ld_get_flag with discovered prerequisite key"],
        )

    def test_tool_presence_does_not_resolve_explicit_deployment_gap(self):
        ctx = AgentContext(
            query="What is the current deployed version?", agent_role="deployment"
        )
        ctx.request_state["_investigations"] = {
            "deployment": {
                "checks": [
                    {
                        "id": "deployment",
                        "question": "Which image is running?",
                        "status": "open",
                        "next_check": "Read the scoped workload",
                    }
                ]
            }
        }
        for name in ("eks_list_clusters", "eks_filter_resources", "harness_get"):
            ctx.tool_calls_log.append({"tool": name, "output": "irrelevant data"})
            gap = completion_gap(ctx)
            assert gap is not None
            self.assertEqual(gap["status"], "continue")

    def test_critic_checks_evidence_semantically_instead_of_regex_short_circuit(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        ctx = AgentContext(
            query="Check whether the new platform is enabled",
            agent_role="auth_services",
        )
        with patch.object(
            verifier,
            "_run_critic",
            return_value={
                "is_correct": False,
                "status": "continue",
                "issues": ["Missing override evidence"],
                "next_investigations": ["Read the code-discovered flag"],
            },
        ) as critic:
            self.assertIsNone(verifier.verify(ctx, "No in repository defaults."))
        critic.assert_called_once()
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
            verifier,
            "_run_critic",
            return_value={
                "is_correct": True,
                "status": "complete",
                "next_investigations": [],
            },
        ):
            answer = verifier.verify(
                ctx, "Repository defaults exclude it. Which environment should I check?"
            )
        assert answer is not None
        self.assertIn("Which environment", answer)
        self.assertEqual(ctx.verifications[-1]["status"], "needs_clarification")
        self.assertFalse(ctx.verifications[-1]["is_correct"])

    def test_verification_is_one_tool_free_review_with_compact_evidence(self):
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        verifier._tool_catalog = {}
        verifier._agent = cast(
            Agent, SimpleNamespace(clone=lambda **kwargs: SimpleNamespace(**kwargs))
        )
        ctx = AgentContext(query="Explain implementation", agent_role="pcomp")
        ctx.tool_calls_log.append(
            {"tool": "repository_read_files", "output": "source" * 10000}
        )
        with patch(
            "src.agents.verification_agent.run_agent",
            return_value='{"is_correct":true,"status":"complete"}',
        ) as run:
            verifier._run_critic(ctx, "supported finding", 3)
        self.assertEqual(run.call_args.args[0].tools, [])
        self.assertEqual(run.call_args.kwargs["max_turns"], 1)
        self.assertLess(len(run.call_args.args[1]), 16000)


class ChecklistTests(unittest.TestCase):
    def setUp(self):
        self._run_ctx = AgentRunContext(
            request_state={
                "_available_tool_names": ["ld_get_flag", "repository_read_files"]
            },
            active_agents=("auth_services",),
        )
        self.token = current_request_context.set(self._run_ctx)
        self.tool = create_investigation_tools()[0]

    def tearDown(self):
        current_request_context.reset(self.token)

    def update(self, **changes):
        check = {"id": "override", "question": "Read override", "status": "open"}
        check.update(changes)
        return self.tool.invoke(
            {"question_type": "current_configuration", "checks": [check]}
        )

    def test_cannot_close_check_without_actual_evidence(self):
        unverified = json.loads(
            self.update(status="checked", evidence_tools=["ld_get_flag"])
        )
        self.assertEqual(unverified["checked_count"], 0)
        self.assertIn(
            "unverified citations: ld_get_flag", " ".join(unverified["notes"])
        )
        self._run_ctx.tool_calls_log.append(
            {"tool": "ld_get_flag", "output": "targeting"}
        )
        verified = json.loads(
            self.update(
                status="checked",
                evidence_tools=["ld_get_flag"],
                finding="Targeting read",
            )
        )
        self.assertEqual(verified["checked_count"], 1)

    def test_user_scope_is_not_a_tool_evidence_source(self):
        result = json.loads(
            self.update(
                status="checked",
                evidence_tools=["user"],
                finding="The user requested November deployment history.",
            )
        )
        self.assertEqual(result["checked_count"], 0)
        self.assertIn("unverified citations: user", " ".join(result["notes"]))

    def test_unattempted_available_source_is_not_a_blocker(self):
        unattempted = json.loads(
            self.update(
                status="blocked", evidence_tools=["ld_get_flag"], finding="Unavailable"
            )
        )
        self.assertEqual(unattempted["checked_count"], 0)
        self.assertIn("kept open", " ".join(unattempted["notes"]))
        self._run_ctx.tool_calls_log.append(
            {"tool": "ld_get_flag", "output": "Error: HTTP 403"}
        )
        blocked = json.loads(
            self.update(
                status="blocked", evidence_tools=["ld_get_flag"], finding="HTTP 403"
            )
        )
        self.assertNotIn("notes", blocked)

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
        checks = self._run_ctx.request_state["_investigations"]["auth_services"][
            "checks"
        ]
        self.assertEqual({check["id"] for check in checks}, {"override", "scope"})


class CompactionTests(unittest.TestCase):
    def test_old_payloads_compact_but_calls_recent_results_and_full_cache_survive(self):
        run = AgentRunContext()
        items = []
        for index in range(18):
            items.extend(
                [
                    {
                        "type": "function_call",
                        "name": "read",
                        "call_id": str(index),
                        "arguments": "{}",
                    },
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
            agent=SimpleNamespace(
                tools=[SimpleNamespace(name="read_investigation_evidence")]
            ),
            model_data=ModelInputData(
                input=items, instructions="original instructions"
            ),
        )
        result = compact_model_input(data)
        self.assertEqual(items, original)
        self.assertEqual(result.instructions, "original instructions")
        self.assertEqual(result.input[-8:], items[-8:])
        self.assertEqual(result.input[0], items[0])
        first_output = cast(dict[str, Any], result.input[1])
        self.assertIn("evidence_id=0", str(first_output.get("output", "")))
        self.assertIn(
            "needle=enabled", evidence_slice(run.request_state, "0", "needle")
        )
        self.assertLess(len(json.dumps(result.input)), len(json.dumps(items)) * 0.8)

    def test_budget_pressure_pages_history_and_keeps_user_constraints(self):
        from src.agents.thread_context import build_thread_query

        query = build_thread_query(
            "Which cell?",
            [
                "[user]: Include QA",
                "[assistant]: " + "x" * 30000 + " old-revision",
                "[user]: Include SGP too",
                "[assistant]: Latest partial result",
            ],
        )
        state = {
            "query": query,
            "_investigation_max_input_tokens": 100000,
            "_investigation_budget_reserved_input_tokens": 80000,
        }
        data = SimpleNamespace(
            context=AgentRunContext(request_state=state),
            agent=SimpleNamespace(
                tools=[SimpleNamespace(name="read_investigation_evidence")]
            ),
            model_data=ModelInputData(
                input=[{"role": "user", "content": query}], instructions=""
            ),
        )
        first_msg = cast(dict[str, Any], compact_model_input(data).input[0])
        content = str(first_msg.get("content", ""))
        for required in (
            "Include QA",
            "Include SGP too",
            "Latest partial result",
            "Which cell?",
        ):
            self.assertIn(required, content)
        self.assertNotIn("old-revision", content)
        (key,) = state["_evidence_outputs"]
        self.assertIn("old-revision", evidence_slice(state, key, "old-revision"))

    def test_no_compaction_without_cache_reader_or_for_small_context(self):
        for output, reader in (("small", True), ("x" * 50000, False)):
            data = SimpleNamespace(
                context=AgentRunContext(),
                agent=SimpleNamespace(
                    tools=[SimpleNamespace(name="read_investigation_evidence")]
                    if reader
                    else []
                ),
                model_data=ModelInputData(
                    input=[
                        {
                            "type": "function_call_output",
                            "call_id": "1",
                            "output": output,
                        }
                    ],
                    instructions="",
                ),
            )
            self.assertIs(compact_model_input(data), data.model_data)

    def test_moderate_inline_outputs_do_not_bust_prompt_cache_below_high_water(self):
        from src.llm.evidence_compaction import _UNCOMPACTED_HIGH_WATER_CHARS

        run = AgentRunContext()
        items = []
        # 10 outputs comfortably below the active high-water mark -> stays cache-stable
        per_output_chars = max(1_000, (_UNCOMPACTED_HIGH_WATER_CHARS // 10) - 2_000)
        for index in range(10):
            items.extend(
                [
                    {
                        "type": "function_call",
                        "name": "read",
                        "call_id": str(index),
                        "arguments": "{}",
                    },
                    {
                        "type": "function_call_output",
                        "call_id": str(index),
                        "output": "x" * per_output_chars,
                    },
                ]
            )
        data = SimpleNamespace(
            context=run,
            agent=SimpleNamespace(
                tools=[SimpleNamespace(name="read_investigation_evidence")]
            ),
            model_data=ModelInputData(input=items, instructions="stable"),
        )
        self.assertIs(compact_model_input(data), data.model_data)

    def test_evidence_store_lineage_tombstones_and_run_local_python_save_evidence(self):
        from src.agents.investigation import _process_cached_evidence, _run_local_python
        from src.llm.evidence_compaction import (
            export_evidence_store,
            hydrate_evidence_store,
            invalidate_evidence,
            store_evidence,
        )

        state: dict[str, Any] = {}
        store_evidence(
            state, "metric-nov", {"vals": [10, 20, 30]}, source_tool="promql"
        )
        store_evidence(state, "metric-unused", {"vals": [999]}, source_tool="promql")
        invalidate_evidence(state, "metric-evicted", reason="evicted")

        py_res = json.loads(
            _run_local_python(
                state,
                """
assert evidence_status("metric-nov") == "live"
assert evidence_status("metric-evicted") == "evicted"
assert get_evidence_json("metric-evicted") is None
d = get_evidence_json("metric-nov")
eid = save_evidence("nov_mean", {"avg": sum(d["vals"]) / len(d["vals"])}, summary="Nov mean")
print("saved", eid)
""",
            )
        )
        self.assertTrue(py_res["ok"])
        self.assertNotIn("available_evidence_ids", py_res)
        self.assertNotIn("available_secret_keys", py_res)
        self.assertEqual(py_res["saved_evidence_ids"], ["py:nov_mean"])
        self.assertIn("was evicted", py_res["stderr"])
        self.assertEqual(
            state["_evidence_meta"]["py:nov_mean"]["derived_from"], ["metric-nov"]
        )

        # Changed upstream overwrite transitively invalidates derived artifact
        store_evidence(state, "metric-nov", {"vals": [100, 200]}, source_tool="promql")
        self.assertNotIn("py:nov_mean", state["_evidence_outputs"])
        miss = _process_cached_evidence(state, "py:nov_mean", "", [], [], 10)
        self.assertIn("invalidated", miss)
        self.assertIn("metric-nov", miss)
        self.assertIn("Do not retry", miss)

        # Export/hydrate preserves tombstones and does NOT invalidate derived results on upstream eviction
        store_evidence(
            state,
            "py:kept_summary",
            {"ok": True},
            source_tool="run_local_python",
            derived_from=["metric-unused"],
        )
        snap = export_evidence_store(state, max_entries=2, max_total_chars=10_000)
        assert snap is not None
        self.assertEqual(snap["version"], 2)
        self.assertEqual(snap["tombstones"]["metric-nov"]["reason"], "evicted")
        rehydrated: dict[str, Any] = {}
        hydrate_evidence_store(rehydrated, snap)
        self.assertIn("py:kept_summary", rehydrated["_evidence_outputs"])
        evicted_msg = evidence_slice(rehydrated, "metric-nov")
        self.assertIn("evicted", evicted_msg)
        self.assertIn("Do not retry", evicted_msg)


class WorkflowTests(unittest.TestCase):
    def orchestrator(self, agent, verifier) -> Any:
        orchestrator: Any = OrchestratorAgent.__new__(OrchestratorAgent)
        orchestrator._config = SimpleNamespace(
            collaboration_max_rounds=3, investigation_max_input_tokens=400000
        )
        agent.get_info = Mock(return_value={"agent": "pcomp"})
        orchestrator._core = SimpleNamespace(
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

    def test_plan_investigate_collate_then_format_order(self):
        events = []
        agent = SimpleNamespace(
            run=Mock(
                side_effect=lambda ctx: events.append("investigate") or "raw findings"
            )
        )
        verifier = SimpleNamespace(
            verify=Mock(side_effect=lambda ctx, draft: events.append("verify") or draft)
        )
        orchestrator = self.orchestrator(agent, verifier)
        orchestrator._core.plan.side_effect = lambda *args, **kwargs: (
            events.append("plan")
            or single_task_plan("pcomp", "Find the relevant implementation")
        )
        orchestrator._core.collate.side_effect = lambda ctx, draft: (
            events.append("collate") or "collated findings"
        )
        orchestrator._team.formatting = SimpleNamespace(
            format_answer=Mock(
                side_effect=lambda *args, **kwargs: (
                    events.append("format") or "formatted findings"
                )
            )
        )
        result = orchestrator._process_query("Explain composition").to_dict()
        self.assertEqual(events, ["plan", "investigate", "collate", "format"])
        self.assertEqual(result["response"], "formatted findings")
        self.assertEqual(result["task_plan"]["tasks"][0]["agent"], "pcomp")

    def test_snapshot_reads_do_not_append_inventory_to_the_response(self):
        def investigate(ctx):
            for cluster, tag in (("qa", "old"), ("pp", "new")):
                ctx.tool_calls_log.append(
                    {
                        "tool": "eks_deployment_snapshot",
                        "input": {
                            "cluster_name": cluster,
                            "namespace": "hs-core",
                            "workload_prefix": "pc",
                        },
                        "output": json.dumps(
                            {
                                "cluster": cluster,
                                "namespace": "hs-core",
                                "complete": True,
                                "deployments": [
                                    {
                                        "workload": "pc",
                                        "ready": 1,
                                        "desired": 1,
                                        "images": [
                                            {"name": "main", "image": f"pc:{tag}"}
                                        ],
                                    }
                                ],
                            }
                        ),
                    }
                )
            return "Human deployer unresolved."

        for collate_error in (None, RuntimeError("synthesis failed")):
            with self.subTest(collate_error=collate_error):
                orchestrator = self.orchestrator(
                    SimpleNamespace(run=Mock(side_effect=investigate)), None
                )
                if collate_error:
                    orchestrator._core.collate.side_effect = collate_error
                answer = orchestrator._process_query(
                    "What is deployed across QA and PP and by whom?"
                ).to_dict()["response"]
                if collate_error:
                    self.assertEqual(answer, "Human deployer unresolved.")
                    self.assertNotIn("pc:new", answer)
                else:
                    self.assertEqual(answer, "Human deployer unresolved.")

    def test_execution_error_before_findings_returns_error_fallback(self):
        orchestrator = self.orchestrator(
            SimpleNamespace(run=Mock(side_effect=RuntimeError("execution failed"))),
            None,
        )
        result = orchestrator._process_query(
            "What is deployed across QA and PP and by whom?"
        ).to_dict()
        self.assertTrue(result.get("error"))
        self.assertIn("try again", result["response"])

    def test_core_collates_without_a_separate_verification_pass(self):
        calls = []

        def investigate(ctx):
            calls.append(ctx)
            ctx.tool_calls_log.append(
                {"tool": "repository_read_files", "output": "default disabled"}
            )
            return "Disabled in defaults."

        agent = SimpleNamespace(run=Mock(side_effect=investigate))
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        with patch.object(
            verifier,
            "_run_critic",
            side_effect=[
                {
                    "is_correct": False,
                    "status": "continue",
                    "issues": ["Defaults do not establish live status"],
                    "next_investigations": ["Read scoped flag targeting"],
                },
                {"is_correct": True, "status": "complete", "next_investigations": []},
            ],
        ) as run_critic:
            orchestrator = self.orchestrator(agent, verifier)
            result = orchestrator._process_query(
                "Is the new client feature enabled?"
            ).to_dict()
            self.assertEqual(result["response"], "Disabled in defaults.")
            self.assertEqual(agent.run.call_count, 1)
            self.assertEqual(orchestrator._core.collate.call_count, 1)
            self.assertEqual(run_critic.call_count, 0)
        orchestrator._team.schedule_learning_review.assert_called_once()

    def test_every_verified_question_category_can_be_reviewed_for_learning(self):
        categories = (
            "implementation",
            "current_configuration",
            "current_deployment",
            "review",
            "documentation",
            "incident",
        )
        for category in categories:
            with self.subTest(category=category):

                def investigate(ctx):
                    ctx.request_state["_investigations"] = {
                        "auth_services": {"question_type": category, "checks": []}
                    }
                    ctx.tool_calls_log.append(
                        {
                            "tool": "repository_read_files",
                            "output": "Source-backed fact",
                        }
                    )
                    return "Supported finding"

                def verify(ctx, draft):
                    ctx.verifications.append({"is_correct": True, "status": "complete"})
                    return draft

                orchestrator = self.orchestrator(
                    SimpleNamespace(run=Mock(side_effect=investigate)),
                    SimpleNamespace(verify=verify),
                )
                orchestrator._process_query("Explain the established behavior")
                review = orchestrator._team.schedule_learning_review
                review.assert_called_once()
                self.assertEqual(
                    review.call_args.args[1], "Explain the established behavior"
                )
                self.assertEqual(review.call_args.args[2], "Supported finding")
                self.assertEqual(
                    review.call_args.args[3][0]["tool"], "repository_read_files"
                )

    def test_partial_final_response_still_reviews_independently_established_facts(self):
        for status in ("blocked", "needs_clarification", "continue", "complete"):
            with self.subTest(status=status):

                def verify(ctx, draft):
                    ctx.verifications.append({"is_correct": False, "status": status})

                    # None requests another verification/follow-up pass. If the
                    # budget runs out, the last partial response still gets a
                    # learning review for any independently established facts.
                    return (
                        draft if status in {"blocked", "needs_clarification"} else None
                    )

                def investigate(ctx):
                    ctx.tool_calls_log.append(
                        {
                            "tool": "repository_read_files",
                            "output": "Source-backed fact",
                        }
                    )
                    return "Partial finding"

                orchestrator = self.orchestrator(
                    SimpleNamespace(run=Mock(side_effect=investigate)),
                    SimpleNamespace(verify=verify),
                )
                orchestrator._process_query("Explain this behavior")
                orchestrator._team.schedule_learning_review.assert_called_once()

    def test_core_owns_final_wording_in_one_collation_pass(self):
        agent = SimpleNamespace(run=Mock(return_value="supported findings"))
        verifier = VerificationAgent.__new__(VerificationAgent)
        verifier._maximum = 3
        with patch.object(
            verifier,
            "_run_critic",
            side_effect=[
                {
                    "is_correct": False,
                    "status": "continue",
                    "issues": ["Narrow this statement"],
                    "next_investigations": [],
                },
                {
                    "is_correct": True,
                    "status": "complete",
                    "issues": [],
                    "next_investigations": [],
                },
            ],
        ):
            orchestrator = self.orchestrator(agent, verifier)
            orchestrator._core.collate.side_effect = None
            orchestrator._core.collate.return_value = "corrected findings"
            result = orchestrator._process_query(
                "Explain how the cache works"
            ).to_dict()
            self.assertEqual(result["response"], "corrected findings")
            agent.run.assert_called_once()


class ResearchBudgetTests(unittest.TestCase):
    def test_shared_budget_stops_research_but_allows_final_synthesis(self):
        run = AgentRunContext(request_state={"_investigation_max_input_tokens": 400000})
        token = current_request_context.set(run)
        try:
            with patch(
                "src.llm.investigation_budget.get_token_tracker",
                return_value=SimpleNamespace(
                    get_totals=lambda: {"total_input_tokens": 400001}
                ),
            ):
                with self.assertRaises(InvestigationBudgetExceeded):
                    check_investigation_budget(["repository_search"])
                check_investigation_budget([])
            self.assertTrue(run.request_state["_research_budget_exhausted"])
        finally:
            current_request_context.reset(token)

    def test_parallel_model_requests_cannot_race_past_shared_budget(self):
        async def scenario():
            run = AgentRunContext(
                request_state={"_investigation_max_input_tokens": 100}
            )
            token = current_request_context.set(run)
            totals = {"total_input_tokens": 0}
            calls = 0
            first_started = asyncio.Event()
            release_first = asyncio.Event()

            async def request():
                nonlocal calls
                calls += 1
                first_started.set()
                await release_first.wait()
                return SimpleNamespace(raw_usage={"input_tokens": 100})

            try:
                with patch(
                    "src.llm.investigation_budget.get_token_tracker",
                    return_value=SimpleNamespace(get_totals=lambda: totals),
                ):
                    first = asyncio.create_task(
                        run_with_investigation_budget(["repository_search"], request)
                    )
                    await first_started.wait()
                    second = asyncio.create_task(
                        run_with_investigation_budget(["repository_search"], request)
                    )
                    await asyncio.sleep(0)
                    self.assertEqual(calls, 1)
                    release_first.set()
                    await first
                    with self.assertRaises(InvestigationBudgetExceeded):
                        await second
                    self.assertEqual(calls, 1)
            finally:
                current_request_context.reset(token)

        asyncio.run(scenario())


class SharedFindingsTests(unittest.TestCase):
    def test_updates_are_shared_between_agents_with_evidence_links(self):
        tools = {tool.name: tool for tool in create_investigation_tools()}
        run = AgentRunContext(
            request_state={"agent_role": "core"},
            tool_calls_log=[
                {
                    "tool": "repository_search",
                    "input": {"query": "cache key"},
                    "output": "cache key uses widget id",
                }
            ],
            active_agents=("pcomp",),
        )
        token = current_request_context.set(run)
        try:
            response = tools["update_shared_findings"].invoke(
                {
                    "findings": [
                        {
                            "id": "cache-key",
                            "status": "supported",
                            "finding": "The cache key includes the widget ID.",
                            "reasoning_chain": [
                                "Repository search located the key builder",
                                "The builder appends widget ID",
                            ],
                            "evidence_tools": ["repository_search", "epoch_to_time"],
                            "sources": ["hs-core-page-compositor/cache/key.go"],
                        }
                    ]
                }
            )
            self.assertNotIn("Error:", response)
            run.active_agents = ("core",)
            visible = tools["read_shared_findings"].invoke({})
            self.assertIn("The cache key includes the widget ID", visible)
            self.assertIn("repository_search", visible)
            self.assertNotIn("epoch_to_time", visible)
            self.assertIn(
                "The builder appends widget ID",
                format_shared_findings(run.request_state),
            )
        finally:
            current_request_context.reset(token)

    def test_shared_findings_pad_accepts_32_entries_in_batched_updates(self):
        tool = {item.name: item for item in create_investigation_tools()}[
            "update_shared_findings"
        ]
        run = AgentRunContext(request_state={"agent_role": "core"})
        token = current_request_context.set(run)
        try:
            for start, count in ((0, 12), (12, 12), (24, 8)):
                findings = [
                    {
                        "id": f"finding-{index}",
                        "status": "inference",
                        "finding": f"Compact finding {index}.",
                    }
                    for index in range(start, start + count)
                ]
                response = tool.invoke({"findings": findings})
                self.assertNotIn("Error:", response)

            response = tool.invoke(
                {
                    "findings": [
                        {
                            "id": "finding-over-limit",
                            "status": "open",
                            "finding": "This evicts the oldest entry and keeps 32.",
                        }
                    ]
                }
            )
            self.assertNotIn("Error:", response)
            self.assertIn(
                "finding-over-limit", run.request_state["_shared_findings"]["items"]
            )
            self.assertEqual(len(run.request_state["_shared_findings"]["items"]), 32)
        finally:
            current_request_context.reset(token)

    def test_investigation_checklist_accepts_16_checks_per_agent(self):
        tool = {item.name: item for item in create_investigation_tools()}[
            "update_investigation"
        ]
        run = AgentRunContext(request_state={"agent_role": "core"})
        token = current_request_context.set(run)
        try:
            for start, count in ((0, 12), (12, 4)):
                response = tool.invoke(
                    {
                        "checks": [
                            {
                                "id": f"check-{index}",
                                "question": f"Check {index}.",
                                "status": "open",
                            }
                            for index in range(start, start + count)
                        ]
                    }
                )
                self.assertNotIn("Error:", response)

            response = tool.invoke(
                {
                    "checks": [
                        {
                            "id": "check-over-limit",
                            "question": "This must exceed the checklist limit.",
                            "status": "open",
                        }
                    ]
                }
            )
            self.assertIn("at most sixteen material checks", response)
            self.assertEqual(
                len(run.request_state["_investigations"]["core"]["checks"]), 16
            )
        finally:
            current_request_context.reset(token)

    def test_prior_thread_findings_are_restored_into_shared_read_tool(self):
        finding = {
            "id": "auth-flow",
            "status": "supported",
            "finding": "Gateway delegates token checks to validator.",
            "reasoning_chain": [
                "Gateway config names validator → call site invokes it"
            ],
            "evidence_tools": ["repository_search"],
            "sources": ["repo/auth.go"],
            "updated_by": "core",
            "updated_at": "2026-11-19T00:00:00+00:00",
        }
        state = {}
        restore_shared_findings(state, [finding])
        run = AgentRunContext(request_state=state, active_agents=("auth_services",))
        token = current_request_context.set(run)
        try:
            visible = {tool.name: tool for tool in create_investigation_tools()}[
                "read_shared_findings"
            ].invoke({})
            self.assertIn("auth-flow", visible)
            self.assertIn("validator", visible)
            self.assertIn("historical", visible)
        finally:
            current_request_context.reset(token)

    def test_shared_findings_reconcile_prunes_dead_evidence_and_evicts_oldest_superseded_first(
        self,
    ):
        from src.agents.shared_findings import (
            reconcile_shared_findings,
            shared_findings,
            upsert_shared_findings,
        )
        from src.llm.evidence_compaction import invalidate_evidence, store_evidence

        state: dict[str, Any] = {}
        store_evidence(state, "metric-live", {"v": 1}, source_tool="promql")
        invalidate_evidence(state, "metric-dead", reason="invalidated")

        upsert_shared_findings(
            state,
            [
                {
                    "id": "f-old",
                    "status": "supported",
                    "finding": "Widget-only",
                    "evidence_ids": ["metric-dead"],
                },
                {
                    "id": "delegation-coralogix-abc",
                    "status": "open",
                    "finding": "transient stub",
                },
            ],
            updated_by="coralogix",
        )
        upsert_shared_findings(
            state,
            [
                {
                    "id": "f-new",
                    "status": "supported",
                    "finding": "All-type",
                    "supersedes": ["f-old"],
                    "evidence_ids": ["metric-live"],
                }
            ],
            updated_by="coralogix",
        )
        stats = reconcile_shared_findings(state, drop_transient_delegations=True)
        self.assertEqual(stats["dropped_stubs"], 1)
        self.assertEqual(stats["pruned_evidence_refs"], 1)
        self.assertEqual(stats["invalidated_findings"], 1)
        by_id = {f["id"]: f for f in shared_findings(state)}
        self.assertNotIn("delegation-coralogix-abc", by_id)
        self.assertEqual(by_id["f-old"]["status"], "superseded")
        self.assertEqual(by_id["f-old"]["superseded_by"], "f-new")
        self.assertTrue(by_id["f-old"]["evidence_invalidated"])
        self.assertEqual(by_id["f-new"]["evidence_ids"], ["metric-live"])


class BudgetTests(unittest.TestCase):
    def test_zero_budget_setting_disables_budget_stop(self):
        run = AgentRunContext(request_state={"_investigation_max_input_tokens": 0})
        token = current_request_context.set(run)
        try:
            with patch(
                "src.llm.investigation_budget.get_token_tracker",
                return_value=SimpleNamespace(
                    get_totals=lambda: {"total_input_tokens": 9000000}
                ),
            ):
                check_investigation_budget(["ld_get_flag"])
            self.assertNotIn("_research_budget_exhausted", run.request_state)
        finally:
            current_request_context.reset(token)

    def test_core_collation_can_use_tools_after_research_budget_exhaustion(self):
        run = AgentRunContext(
            request_state={
                "_investigation_max_input_tokens": 400000,
                "_research_budget_exhausted": True,
                "_core_collating": True,
            },
            active_agents=("core",),
        )
        token = current_request_context.set(run)
        try:
            with patch(
                "src.llm.investigation_budget.get_token_tracker",
                return_value=SimpleNamespace(
                    get_totals=lambda: {"total_input_tokens": 400001}
                ),
            ):
                check_investigation_budget(["repository_search"])
            self.assertTrue(run.request_state["_research_budget_exhausted"])
        finally:
            current_request_context.reset(token)

    def test_delegates_still_obey_budget_during_core_collation(self):
        run = AgentRunContext(
            request_state={
                "_investigation_max_input_tokens": 400000,
                "_research_budget_exhausted": True,
                "_core_collating": True,
            },
            active_agents=("pcomp",),
        )
        token = current_request_context.set(run)
        try:
            with patch(
                "src.llm.investigation_budget.get_token_tracker",
                return_value=SimpleNamespace(
                    get_totals=lambda: {"total_input_tokens": 400001}
                ),
            ):
                with self.assertRaises(InvestigationBudgetExceeded):
                    check_investigation_budget(["repository_search"])
        finally:
            current_request_context.reset(token)
