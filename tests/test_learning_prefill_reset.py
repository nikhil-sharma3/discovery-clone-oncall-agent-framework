import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from src.services.memory.learning_repository import LearningRepository


class LearningPrefillResetTests(unittest.TestCase):
    def repository(self, records):
        session = Mock()
        session.execute.return_value.scalars.return_value.all.return_value = records
        repository = LearningRepository.__new__(LearningRepository)
        repository._transaction = lambda: nullcontext(session)
        return repository, session

    def test_clears_revision_history_and_requeues_all_pending_records(self):
        records = [
            SimpleNamespace(
                metadata_json={
                    "status": "pending",
                    "historical_prefill": {"status": "complete", "attempts": 3},
                    "refinement": {"revision": 4, "messages": ["old discussion"]},
                    "facts": ["preserved"],
                }
            ),
            SimpleNamespace(
                metadata_json={
                    "status": "pending",
                    "refinement": {"revision": 1, "messages": ["old proposal"]},
                    "facts": ["preserved"],
                }
            ),
            SimpleNamespace(
                metadata_json={
                    "status": "approved",
                    "refinement": {"revision": 2, "messages": ["applied discussion"]},
                    "facts": ["preserved"],
                }
            ),
        ]
        repository, session = self.repository(records)

        result = repository.clear_learning_refinements_and_requeue_pending()

        self.assertEqual(result, {"refinements_cleared": 3, "pending_requeued": 2})
        for record in records:
            self.assertNotIn("refinement", record.metadata_json)
            self.assertEqual(record.metadata_json["facts"], ["preserved"])
        self.assertNotIn("historical_prefill", records[0].metadata_json)
        self.assertEqual(records[2].metadata_json["status"], "approved")
        sql = str(session.execute.call_args.args[0])
        self.assertIn("agent_memories.memory_type =", sql)
        self.assertIn("agent_memories.database_key =", sql)

    def test_does_not_reset_while_prefill_has_a_live_claim(self):
        records = [
            SimpleNamespace(
                metadata_json={
                    "status": "pending",
                    "historical_prefill": {
                        "status": "processing",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                    "refinement": {"revision": 1},
                }
            )
        ]
        repository, _session = self.repository(records)

        with self.assertRaisesRegex(ValueError, "still processing"):
            repository.clear_learning_refinements_and_requeue_pending()

        self.assertIn("refinement", records[0].metadata_json)
        self.assertEqual(
            records[0].metadata_json["historical_prefill"]["status"], "processing"
        )


if __name__ == "__main__":
    unittest.main()
