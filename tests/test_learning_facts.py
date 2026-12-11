import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from pydantic import BaseModel

from src.agents.tools.knowledge_tools import create_knowledge_tools
from src.agents.tools.learning_facts import (
    framework_auto_approval_blocker,
    grounded_facts,
)
from src.agents.tools.tool_def import ToolDef
from src.api.learning_routes import register_learning_routes
from src.api.types import AgentFlask
from src.llm.run_context import AgentRunContext, current_request_context
from src.services.memory.learning_repository import LearningRepository

QUOTE = 'if request.Platform == "kepler" { return applyEnrichment(request) }'


class FactLearningTests(unittest.TestCase):
    def setUp(self):
        self.context = AgentRunContext(
            tool_calls_log=[
                {
                    "tool": "repository_read_files",
                    "input": {
                        "files": [
                            {
                                "repo": "service",
                                "path": "app/config.go",
                                "ref": "a" * 40,
                            }
                        ]
                    },
                    "output": "resolved commit: " + "a" * 40 + "\n" + QUOTE,
                }
            ]
        )
        token = current_request_context.set(self.context)
        self.addCleanup(current_request_context.reset, token)
        self.memory = Mock()
        self.memory.find_learning_duplicate.return_value = None
        self.memory.save_learning.return_value = "learning-id"
        self.judge = Mock()
        self.judge.json_response.return_value = {
            "decision": "approve",
            "reason": "explicit code branch",
        }

    def save(self, judge="default", quote=QUOTE, tool="repository_read_files"):
        tools = create_knowledge_tools(
            self.memory,
            self.judge if judge == "default" else judge,
            picker_model_id="test-model",
        )
        save = next(item for item in tools if item.name == "save_learning")
        return save.invoke(
            {
                "title": "Platform branch at inspected revision",
                "facts": [
                    {
                        "statement": "The inspected code calls applyEnrichment when request.Platform is kepler.",
                        "evidence": [{"tool": tool, "quote": quote}],
                    }
                ],
            }
        )

    def test_matched_fact_retains_source_path_revision_and_waits_for_approval(self):
        self.judge.json_response.return_value = {
            "decision": "pending",
            "reason": "the source supports the observation but review remains open",
        }
        self.assertIn("PENDING", self.save())
        saved = self.memory.save_learning.call_args.kwargs
        source = saved["facts"][0]["evidence"][0]["source"]
        self.assertEqual(source["files"][0]["path"], "app/config.go")
        self.assertEqual(source["resolved_commits"], ["a" * 40])
        self.assertEqual(saved["facts"][0]["evidence"][0]["quote"], QUOTE)

    def test_custom_repository_ref_cannot_auto_approve_durable_code_learning(self):
        custom_ref_context = AgentRunContext(
            tool_calls_log=[
                {
                    "tool": "repository_read_files",
                    "input": {
                        "files": [
                            {
                                "repo": "service",
                                "path": "app.go",
                                "ref": "feature-branch",
                            }
                        ]
                    },
                    "output": "code behavior " + QUOTE,
                }
            ]
        )
        token = current_request_context.set(custom_ref_context)
        self.addCleanup(current_request_context.reset, token)
        self.judge.json_response.return_value = {
            "decision": "verified",
            "reason": "supported",
        }

        result = self.save()

        self.assertIn("PENDING", result)
        fact = self.memory.save_learning.call_args.kwargs["facts"][0]
        self.assertIn("custom ref", framework_auto_approval_blocker([fact]))
        self.memory.update_learning_status.assert_not_called()

    def test_cached_large_result_can_ground_a_full_response_excerpt(self):
        class EmptyInput(BaseModel):
            pass

        quote = "A cached response excerpt beyond the compact tool page."
        tool = ToolDef(
            name="repository_read_files",
            description="large source reader",
            func=lambda: ("x" * 500_010) + quote,
            args_schema=EmptyInput,
        )
        result = tool.invoke({})
        self.assertIn("evidence_id", result)
        self.assertIn(quote, str(self.context.request_state["_evidence_outputs"]))

        facts = grounded_facts(
            [
                {
                    "statement": "A reusable source claim supported by a cached result.",
                    "evidence": [{"tool": "repository_read_files", "quote": quote}],
                }
            ]
        )
        self.assertEqual(facts[0]["evidence"][0]["quote"], quote)

    def test_local_evidence_processing_retains_original_source_provenance(self):
        quote = "the original MCP response contains this selected field"
        self.context.request_state["_evidence_outputs"] = {"evidence-1": quote}
        self.context.request_state["_evidence_source_records"] = {
            "evidence-1": {
                "tool": "repository_read_files",
                "input": {"files": [{"repo": "service", "path": "app.go"}]},
                "status": "succeeded",
                "provider": "repository",
            }
        }
        self.context.tool_calls_log = [
            {
                "tool": "process_investigation_evidence",
                "input": {"evidence_id": "evidence-1", "fields": ["value"]},
                "output": '{"evidence_id":"evidence-1","items":[{"value":"'
                + quote
                + '"}]}',
                "status": "success",
            }
        ]

        facts = grounded_facts(
            [
                {
                    "statement": "A reusable behavior supported by selected source data.",
                    "evidence": [
                        {
                            "tool": "process_investigation_evidence",
                            "quote": quote,
                        }
                    ],
                }
            ]
        )

        self.assertEqual(facts[0]["evidence"][0]["tool"], "repository_read_files")
        self.assertEqual(facts[0]["evidence"][0]["source"]["ref"], "HEAD")

    def test_user_correction_can_be_proposed_as_pending_unverified_inference(self):
        user_claim = (
            "seceng gateway auth service is the name of the service for auth gateway"
        )
        self.context.request_state["_learning_user_statements"] = [user_claim]
        tools = create_knowledge_tools(
            self.memory, self.judge, picker_model_id="test-model"
        )
        save = next(item for item in tools if item.name == "save_learning")
        result = save.invoke(
            {
                "title": "Possible user-reported service mapping (unverified)",
                "facts": [
                    {
                        "kind": "inference",
                        "statement": "User reports SecEng Gateway Auth is the service name for Auth Gateway.",
                        "evidence": [
                            {
                                "tool": "user_query",
                                "quote": user_claim,
                                "location": "user_query",
                            },
                        ],
                    }
                ],
            }
        )
        self.assertIn("PENDING", result)
        saved_fact = self.memory.save_learning.call_args.kwargs["facts"][0]
        self.assertEqual(saved_fact["kind"], "inference")
        self.assertEqual(
            saved_fact["evidence"][0]["source"]["status"], "unverified_pending_review"
        )
        self.assertEqual(saved_fact["evidence"][0]["source"]["message_index"], 0)

    def test_assistant_thread_text_cannot_be_cited_as_a_user_statement(self):
        self.context.request_state["_learning_user_statements"] = [
            "User asks about the auth service mapping."
        ]
        tools = create_knowledge_tools(
            self.memory, self.judge, picker_model_id="test-model"
        )
        save = next(item for item in tools if item.name == "save_learning")
        result = save.invoke(
            {
                "title": "User-reported mapping",
                "facts": [
                    {
                        "kind": "inference",
                        "statement": "User reports the service is auth gateway.",
                        "evidence": [
                            {
                                "tool": "user_query",
                                "quote": "Assistant previously claimed this service is auth gateway.",
                                "location": "user_query",
                            }
                        ],
                    }
                ],
            }
        )
        self.assertIn("rejected", result)
        self.memory.save_learning.assert_not_called()

    def test_approval_promotes_inference_to_fact_for_future_search(self):
        record = SimpleNamespace(
            memory_id="learning-id",
            memory_type="knowledge",
            question="Possible user-reported service mapping (unverified)",
            content="Inference (unverified; human review required): example mapping",
            embedding_query=None,
            metadata_json={
                "status": "pending",
                "evidence_checked": True,
                "observed_at": "2026-11-17T00:00:00+00:00",
                "when_to_use": "When routing auth service investigations",
                "facts": [
                    {
                        "kind": "inference",
                        "statement": "SecEng Gateway Auth is the service name for Auth Gateway.",
                        "evidence": [
                            {
                                "tool": "user_query",
                                "location": "user_query",
                                "quote": "the user-provided mapping",
                                "source": {
                                    "kind": "user_provided_claim",
                                    "status": "unverified_pending_review",
                                },
                            }
                        ],
                    }
                ],
            },
        )
        session = Mock()
        session.execute.return_value.scalar_one_or_none.return_value = record
        repository = LearningRepository.__new__(LearningRepository)
        repository._transaction = lambda: nullcontext(session)
        repository._embed_one = Mock(return_value=[0.0] * 1024)

        self.assertTrue(repository.update_learning_status("learning-id", "approved"))

        self.assertEqual(record.metadata_json["facts"][0]["kind"], "observation")
        self.assertEqual(record.metadata_json["facts"][0]["proposed_kind"], "inference")
        self.assertEqual(
            record.metadata_json["facts"][0]["evidence"][0]["source"]["status"],
            "accepted_by_human_review",
        )
        self.assertEqual(record.question, "user-reported service mapping")
        self.assertIn("Fact: SecEng Gateway Auth", record.content)
        self.assertNotIn("unverified", record.content)
        repository._embed_one.assert_called_once_with(
            "user-reported service mapping\nWhen routing auth service investigations\n"
            "SecEng Gateway Auth is the service name for Auth Gateway."
        )

    def test_exact_repeat_skips_quality_judge_and_preserves_existing_review_status(
        self,
    ):
        self.memory.find_learning_duplicate.return_value = {
            "memory_id": "original",
            "status": "rejected",
        }
        result = self.save()
        self.assertIn("already exists", result)
        self.assertIn("status=rejected", result)
        self.judge.json_response.assert_not_called()
        self.memory.save_learning.assert_not_called()

    def test_unavailable_duplicate_check_fails_closed_with_a_diagnostic(self):
        self.memory.find_learning_duplicate.side_effect = RuntimeError(
            "fixture database unavailable"
        )
        with self.assertLogs(
            "src.agents.tools.knowledge_tools", level="WARNING"
        ) as logs:
            result = self.save()
        self.assertIn("duplicate check unavailable", result)
        self.assertIn("fixture database unavailable", logs.output[0])
        self.judge.json_response.assert_not_called()
        self.memory.save_learning.assert_not_called()

    def test_invented_quotes_and_failed_sources_cannot_be_saved(self):
        self.assertIn(
            "rejected",
            self.save(quote="A fabricated source excerpt that never appeared"),
        )
        self.context.tool_calls_log[0]["output"] = "Error: source unavailable " + QUOTE
        self.assertIn("rejected", self.save())
        self.judge.json_response.assert_not_called()
        self.memory.save_learning.assert_not_called()

    def test_agent_conclusions_are_not_independent_evidence(self):
        self.context.tool_calls_log = [{"tool": "delegate_to_core", "output": QUOTE}]
        self.assertIn(
            "not independent source evidence", self.save(tool="delegate_to_core")
        )
        self.memory.save_learning.assert_not_called()

    def test_synthesized_code_answers_are_not_source_evidence(self):
        self.context.tool_calls_log = [
            {"tool": "sourcebot_ask_codebase", "output": QUOTE}
        ]
        self.assertIn(
            "not independent source evidence", self.save(tool="sourcebot_ask_codebase")
        )
        self.memory.save_learning.assert_not_called()

    def test_absent_failed_and_invalid_judges_remain_pending(self):
        self.assertIn("PENDING", self.save(judge=None))
        self.judge.json_response.side_effect = RuntimeError("unavailable")
        self.assertIn("PENDING", self.save())
        self.judge.json_response.side_effect = None
        self.judge.json_response.return_value = None
        self.assertIn("PENDING", self.save())
        self.assertEqual(self.memory.save_learning.call_count, 3)

    def test_unsupported_causal_inference_rejected_by_factual_review(self):
        self.judge.json_response.return_value = {
            "decision": "reject",
            "reason": "causality is not established by the quote",
        }
        self.assertIn("causality is not established", self.save())
        self.memory.save_learning.assert_not_called()

    def test_persistence_rejects_free_form_records_before_embedding_or_writes(self):
        repository = LearningRepository.__new__(LearningRepository)
        repository._embed_one = Mock()
        with self.assertRaisesRegex(ValueError, "Free-form"):
            repository.save_learning(
                title="Guess",
                content="Probably a cache issue",
                category="debugging",
                db_key="agent",
            )
        repository._embed_one.assert_not_called()

    def test_legacy_approval_requires_checked_evidence(self):
        repository = LearningRepository.__new__(LearningRepository)
        session = Mock()
        session.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(
            metadata_json={"status": "pending"}
        )
        repository._transaction = lambda: nullcontext(session)
        with self.assertRaisesRegex(ValueError, "no checked investigation evidence"):
            repository.update_learning_status("legacy-id", "approved")

    def test_free_form_api_cannot_bypass_investigation_evidence(self):
        app = AgentFlask(__name__)
        app.services = SimpleNamespace(
            memory_db_manager=SimpleNamespace(get=lambda: self.memory)
        )
        register_learning_routes(app)
        response = app.test_client().post(
            "/learnings", json={"title": "Guess", "content": "Probably Redis"}
        )
        self.assertEqual(response.status_code, 400)
        self.memory.save_learning.assert_not_called()
