import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from src.api.learning_routes import register_learning_routes
from src.api.types import AgentFlask


class LearningReviewTests(unittest.TestCase):
    def make_app(self, memory):
        app = AgentFlask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "src/api/templates"))
        app.testing = True
        app.services = SimpleNamespace(memory_db_manager=SimpleNamespace(get=lambda: memory))
        register_learning_routes(app)
        return app.test_client()

    def test_review_page_loads_without_database_and_api_explains_unavailability(self):
        client = self.make_app(None)
        self.assertEqual(client.get("/learnings/review").status_code, 200)
        response = client.get("/learnings?status=pending&limit=25")
        self.assertEqual(response.status_code, 503)
        self.assertIn("disabled", response.get_json()["error"])
        self.assertEqual(client.patch("/learnings/example", json={"status": "approved"}).status_code, 503)

    def test_listing_preserves_review_evidence_and_honors_pagination(self):
        fact = {
            "statement": "A source-backed fact",
            "evidence": [{"tool": "repository_read_files", "quote": "source excerpt"}],
        }
        record = {"memory_id": "example", "title": "Example", "provenance": {"evidence_checked": True, "facts": [fact]}}
        memory = Mock()
        memory.list_learnings.return_value = ([record], 26)
        client = self.make_app(memory)
        response = client.get("/learnings?status=pending&db_key=agent&limit=25&offset=25")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["learnings"][0]["provenance"]["facts"], [fact])
        memory.list_learnings.assert_called_once_with(status="pending", db_key="agent", limit=25, offset=25)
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
        memory.update_learning_status.side_effect = ValueError("Legacy learning has no checked investigation evidence")
        client = self.make_app(memory)
        response = client.patch("/learnings/legacy", json={"status": "approved"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("no checked investigation evidence", response.get_json()["error"])
        memory.update_learning_status.side_effect = None
        memory.update_learning_status.return_value = True
        self.assertEqual(client.patch("/learnings/legacy", json={"status": "rejected"}).status_code, 200)
        memory.update_learning_status.assert_called_with("legacy", "rejected")

    def test_unknown_record_and_invalid_status_do_not_appear_successful(self):
        memory = Mock()
        memory.update_learning_status.return_value = False
        client = self.make_app(memory)
        self.assertEqual(client.patch("/learnings/missing", json={"status": "approved"}).status_code, 404)
        memory.update_learning_status.reset_mock()
        self.assertEqual(client.patch("/learnings/example", json={"status": "pending"}).status_code, 400)
        memory.update_learning_status.assert_not_called()
