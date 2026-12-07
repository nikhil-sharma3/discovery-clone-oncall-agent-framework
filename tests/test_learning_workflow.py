import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from src.agents.orchestrator_agent import OrchestratorAgent
from src.agents.response_formatter import ResponseFormatter
from src.agents.shared_findings import upsert_shared_findings
from src.agents.task_plan import single_task_plan
from src.agents.learning_workflow import (
    _bounded_input,
    _learning_shared_findings,
    _review_learning,
    _successful_evidence,
    schedule_learning_review,
)


class LearningWorkflowTests(unittest.TestCase):
    def test_evidence_can_come_from_any_agent_and_any_query_source(self):
        calls = [
            {
                "tool": "ld_get_flag",
                "input": {"project": "auth"},
                "output": "flag enabled",
            },
            {
                "tool": "eks_get_resource",
                "input": {"namespace": "hs-core"},
                "output": "replicas: 2",
            },
            {"tool": "coralogix_query_promql", "output": "Error: unavailable"},
            {"tool": "delegate_to_auth_services", "output": "The flag is enabled"},
        ]

        evidence = _successful_evidence(
            calls, {"ld_get_flag", "eks_get_resource", "coralogix_query_promql"}
        )

        self.assertEqual(
            [item["tool"] for item in evidence], ["ld_get_flag", "eks_get_resource"]
        )

    def test_learning_evidence_keeps_local_harness_query_scope_and_page_settings(self):
        source = {
            "org_id": "hotstar",
            "project_id": "bff",
            "pipeline_identifier": "BindersCellDeployment",
            "pipeline_name": "Binders Cell Deployment",
            "page": 3,
            "size": 5,
            "max_pages": 20,
            "all_pages": True,
            "service_identifiers": ["searchBinders"],
            "environment_identifiers": ["account.prod_sgp"],
        }

        bounded = _bounded_input(source)

        self.assertEqual(bounded, source)
        evidence = _successful_evidence(
            [
                {
                    "tool": "local_harness_list_executions",
                    "input": source,
                    "output": '{"pagination":{"nextPage":6,"complete":false}}',
                }
            ],
            {"local_harness_list_executions"},
        )
        self.assertEqual(evidence[0]["input"], source)

    def test_shared_findings_are_bounded_candidates_not_raw_state(self):
        findings = [
            {
                "id": f"finding-{index}",
                "status": "unreviewed",
                "finding": "A reusable service-specific finding." * 20,
                "sources": ["repository_read_files"],
                "updated_at": "not part of learning input",
            }
            for index in range(40)
        ]
        compact = _learning_shared_findings(findings)
        self.assertLessEqual(len(compact), 32)
        self.assertLessEqual(len(str(compact)), 16_000)
        self.assertNotIn("updated_at", compact[0])
        self.assertLessEqual(len(compact[0]["finding"]), 400)

    def test_shared_findings_alone_schedule_review_for_evidence_reconciliation(self):
        findings = [{"id": "finding-1", "status": "unreviewed", "finding": "Candidate"}]
        with (
            patch(
                "src.agents.learning_workflow._review_learning",
                new=Mock(return_value=object()),
            ) as review,
            patch("src.agents.learning_workflow.submit_async") as submit,
        ):
            schedule_learning_review(
                knowledge_agent=object(),
                agent_role="core",
                query="Investigate behavior",
                solution="Partial answer",
                tool_calls=[],
                evidence_tools=set(),
                shared_findings=findings,
            )
            self.assertEqual(
                review.call_args.kwargs["shared_findings"][0]["finding"],
                "Candidate",
            )
            submit.assert_called_once()

    def test_review_prompt_includes_candidates_and_requires_source_support(self):
        findings = [
            {
                "id": "finding-1",
                "status": "unreviewed",
                "finding": "The PComp loader drains plugin generations before replacement.",
                "sources": ["repository_read_files"],
            }
        ]
        captured = {}

        async def runner(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return object()

        with patch("src.agents.learning_workflow.Runner.run", new=runner):
            import asyncio

            asyncio.run(
                _review_learning(
                    knowledge_agent=object(),
                    agent_role="core",
                    query="Investigate behavior",
                    solution="Partial findings",
                    evidence=[],
                    user_statements=[],
                    code_was_read=False,
                    shared_findings=findings,
                )
            )
        prompt = captured["args"][1]
        self.assertIn("PComp loader drains plugin generations", prompt)
        self.assertIn(
            "Shared findings below are navigation summaries, not evidence; do not cite them as proof.",
            prompt,
        )
        self.assertIn("when_to_use reusable across investigations", prompt)
        self.assertIn(
            "If no reusable domain fact is supported, do not save anything.", prompt
        )

    def test_orchestrator_hands_completed_shared_findings_to_learning_review(self):
        orchestrator = OrchestratorAgent.__new__(OrchestratorAgent)
        orchestrator._config = SimpleNamespace(
            collaboration_max_rounds=3,
            investigation_max_input_tokens=100_000,
        )
        finding = {
            "id": "pcomp-plugin-lifecycle",
            "status": "supported",
            "finding": "PComp drains the prior plugin generation before replacement.",
            "evidence_tools": ["repository_read_files"],
            "sources": ["hs-core-page-compositor"],
        }

        def execute(ctx, _plan):
            upsert_shared_findings(
                ctx.request_state,
                [finding],
                updated_by="pcomp",
            )
            ctx.tool_calls_log.append(
                {"tool": "repository_read_files", "output": "Source excerpt"}
            )
            return "Source-backed investigation finding"

        orchestrator._core = SimpleNamespace(
            plan=Mock(return_value=single_task_plan("pcomp", "Inspect lifecycle")),
            execute_plan=Mock(side_effect=execute),
            get_info=Mock(return_value={"agent": "core"}),
            collate=Mock(side_effect=lambda _ctx, draft: draft),
        )
        orchestrator._team = SimpleNamespace(
            available_tool_names=Mock(return_value=["repository_read_files"]),
            prepare_tool_selection=Mock(return_value={}),
            formatting=ResponseFormatter(),
            schedule_learning_review=Mock(),
        )

        orchestrator._process_query("Inspect PComp plugin lifecycle")

        proposed_findings = (
            orchestrator._team.schedule_learning_review.call_args.kwargs[
                "shared_findings"
            ]
        )
        self.assertEqual(proposed_findings[0]["id"], finding["id"])


if __name__ == "__main__":
    unittest.main()
