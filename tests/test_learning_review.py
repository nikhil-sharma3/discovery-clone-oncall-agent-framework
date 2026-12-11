import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from src.api.learning_routes import register_learning_routes
from src.api.types import AgentFlask


class LearningReviewTests(unittest.TestCase):
    def make_app(self, memory, jobs=None):
        app = AgentFlask(
            __name__,
            template_folder=str(
                Path(__file__).resolve().parents[1] / "src/api/templates"
            ),
        )
        app.testing = True
        app.extensions["core_query_jobs"] = jobs
        app.services = SimpleNamespace(
            memory_db_manager=SimpleNamespace(get=lambda: memory),
            rate_limiter=SimpleNamespace(can_accept_request=lambda _amount: (True, {})),
        )
        register_learning_routes(app)
        return app.test_client()

    def test_review_page_loads_without_database_and_api_explains_unavailability(self):
        client = self.make_app(None)
        self.assertEqual(client.get("/learnings/review").status_code, 200)
        response = client.get("/learnings?status=pending&limit=25")
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.get_json()["error"])
        self.assertEqual(
            client.patch("/learnings/example", json={"status": "approved"}).status_code,
            503,
        )
        self.assertEqual(client.post("/learnings/prefill/reset").status_code, 503)

    def test_review_page_defaults_to_all_statuses_and_exposes_create_form(self):
        page = self.make_app(None).get("/learnings/review").get_data(as_text=True)
        self.assertIn('<option value="">All statuses</option>', page)
        self.assertIn('id="create-learning"', page)
        self.assertIn('id="reset-prefill-button"', page)

    def test_prefill_reset_clears_revision_history_and_requeues_pending(self):
        memory = Mock()
        memory.clear_learning_refinements_and_requeue_pending.return_value = {
            "refinements_cleared": 8,
            "pending_requeued": 6,
        }

        response = self.make_app(memory).post("/learnings/prefill/reset")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"refinements_cleared": 8, "pending_requeued": 6},
        )
        memory.clear_learning_refinements_and_requeue_pending.assert_called_once_with()

    def test_prefill_reset_rejects_an_active_review(self):
        memory = Mock()
        memory.clear_learning_refinements_and_requeue_pending.side_effect = ValueError(
            "Historical prefill is still processing a learning. Wait for it to finish, then retry."
        )

        response = self.make_app(memory).post("/learnings/prefill/reset")

        self.assertEqual(response.status_code, 409)
        self.assertIn("still processing", response.get_json()["error"])

    def test_prefill_approves_existing_verified_facts_without_rewriting_them(self):
        learning = {
            "memory_id": "learning-id",
            "title": "Reusable service behavior",
            "content": "Existing evidence-backed content",
            "category": "knowledge",
            "when_to_use": "When investigating this service behavior",
            "status": "pending",
            "provenance": {
                "evidence_checked": True,
                "facts": [
                    {
                        "kind": "observation",
                        "statement": "A reusable behavior established by source evidence.",
                        "evidence": [
                            {
                                "tool": "repository_read_files",
                                "location": "output",
                                "quote": "source excerpt proves the behavior",
                                "source": {"ref": "HEAD"},
                            }
                        ],
                    }
                ],
            },
            "refinement": {"revision": 0, "messages": []},
        }
        memory = Mock()
        memory.list_learnings.return_value = (
            [{"memory_id": "learning-id", "provenance": {}}],
            1,
        )
        memory.get_learning_for_refinement.return_value = learning
        memory.claim_historical_learning_prefill.return_value = True
        memory.update_learning_status.return_value = True

        class Jobs:
            def __init__(self):
                self.handlers = {}

            def register_handler(self, name, handler):
                self.handlers[name] = handler

        jobs = Jobs()
        audit = Mock()
        audit.historical_learning_prefill_counts.return_value = {"eligible": 0}
        audit.claim_historical_learning_prefill.return_value = None
        agent = SimpleNamespace(
            _team=SimpleNamespace(_llm=Mock()),
            _config=SimpleNamespace(llm=SimpleNamespace(knowledge_model_id="judge")),
        )
        app = AgentFlask(__name__)
        app.testing = True
        app.extensions["core_query_jobs"] = jobs
        app.services = SimpleNamespace(
            memory_db_manager=SimpleNamespace(get=lambda: memory),
            audit_log=audit,
            agent=agent,
            rate_limiter=SimpleNamespace(can_accept_request=lambda _amount: (True, {})),
        )
        register_learning_routes(app)

        with patch(
            "src.api.learning_routes.evaluate_learning_assessment",
            return_value=("verified", "facts and generality are supported"),
        ):
            result = jobs.handlers["historical_learning_prefill"](
                {"job_started_at": datetime.now(timezone.utc).isoformat()},
                "job-id",
                Mock(),
            )

        self.assertEqual(result["pending_auto_approved"], 1)
        memory.update_learning_status.assert_called_once_with(
            "learning-id", "approved", approval_source="framework"
        )
        memory.save_learning_refinement_turn.assert_not_called()

    def test_direct_creation_saves_pending_user_inference_and_queues_first_pass(self):
        memory = Mock()
        memory.save_learning.return_value = "learning-id"
        jobs = Mock()
        jobs.start.return_value = str(uuid.uuid4())
        client = self.make_app(memory, jobs=jobs)
        statement = ("General traffic reaches the default cell. " * 12)[:479] + "."
        response = client.post(
            "/learnings",
            json={"statement": statement, "title": "Auth identity behavior"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["memory_id"], "learning-id")
        saved = memory.save_learning.call_args
        self.assertEqual(saved.args[1], "User-reported: " + statement)
        fact = saved.kwargs["facts"][0]
        self.assertLessEqual(len(fact["statement"]), 500)
        self.assertEqual(fact["kind"], "inference")
        self.assertEqual(fact["evidence"][0]["quote"], statement)
        self.assertEqual(
            fact["evidence"][0]["source"]["status"], "unverified_pending_review"
        )
        payload = jobs.start.call_args.kwargs["payload"]
        self.assertEqual(payload["learning_id"], "learning-id")
        self.assertIn("first-pass refinement", payload["message"])

    def test_direct_creation_rejects_invalid_statement_without_saving(self):
        memory = Mock()
        client = self.make_app(memory, jobs=Mock())
        response = client.post("/learnings", json={"statement": "too short"})
        self.assertEqual(response.status_code, 400)
        memory.save_learning.assert_not_called()

    def test_listing_preserves_review_evidence_and_honors_pagination(self):
        fact = {
            "statement": "A source-backed fact",
            "evidence": [{"tool": "repository_read_files", "quote": "source excerpt"}],
        }
        record = {
            "memory_id": "example",
            "title": "Example",
            "provenance": {"evidence_checked": True, "facts": [fact]},
        }
        memory = Mock()
        memory.list_learnings.return_value = ([record], 26)
        client = self.make_app(memory)
        response = client.get(
            "/learnings?status=pending&db_key=agent&limit=25&offset=25"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["learnings"][0]["provenance"]["facts"], [fact]
        )
        memory.list_learnings.assert_called_once_with(
            status="pending", db_key="agent", limit=25, offset=25
        )
        memory.update_learning_status.assert_not_called()

    def test_checked_approval_uses_existing_status_update(self):
        memory = Mock()
        memory.update_learning_status.return_value = True
        client = self.make_app(memory)
        response = client.patch("/learnings/example", json={"status": "approved"})
        self.assertEqual(response.status_code, 200)
        memory.update_learning_status.assert_called_once_with("example", "approved")

    def test_approval_validation_error_remains_visible_and_rejection_still_works(self):
        memory = Mock()
        memory.update_learning_status.side_effect = ValueError(
            "Legacy learning has no checked investigation evidence"
        )
        client = self.make_app(memory)
        response = client.patch("/learnings/legacy", json={"status": "approved"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("no checked investigation evidence", response.get_json()["error"])
        memory.update_learning_status.side_effect = None
        memory.update_learning_status.return_value = True
        self.assertEqual(
            client.patch("/learnings/legacy", json={"status": "rejected"}).status_code,
            200,
        )
        memory.update_learning_status.assert_called_with("legacy", "rejected")

    def test_unknown_record_and_invalid_status_do_not_appear_successful(self):
        memory = Mock()
        memory.update_learning_status.return_value = False
        client = self.make_app(memory)
        self.assertEqual(
            client.patch("/learnings/missing", json={"status": "approved"}).status_code,
            404,
        )
        memory.update_learning_status.reset_mock()
        self.assertEqual(
            client.patch("/learnings/example", json={"status": "pending"}).status_code,
            400,
        )
        memory.update_learning_status.assert_not_called()
