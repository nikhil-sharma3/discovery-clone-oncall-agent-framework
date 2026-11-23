import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.api.playground_conversations import PlaygroundConversations
from src.db.models import PlaygroundConversationRecord


class FakeSession:
    def __init__(self, records):
        self.records = records

    def get(self, model, key):
        if model is PlaygroundConversationRecord:
            return self.records.get(key)
        return None

    def add(self, record):
        self.records[record.conversation_id] = record

    def execute(self, _statement):
        return None

    def commit(self):
        return None

    def rollback(self):
        return None

    def delete(self, record):
        self.records.pop(record.conversation_id, None)

    def close(self):
        return None


class PlaygroundConversationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.records = {}
        self.session_factory = lambda: FakeSession(self.records)

    def test_transcript_is_readable_from_another_store_instance(self):
        conversation_id = str(uuid4())
        messages = [
            {"role": "user", "content": "Why did deployment fail?"},
            {"role": "assistant", "content": "The rollout stopped at readiness."},
        ]
        writer = PlaygroundConversations(self.session_factory)
        reader = PlaygroundConversations(self.session_factory)

        writer.save(conversation_id, messages)

        self.assertEqual(reader.load(conversation_id), messages)

    def test_expired_transcript_is_deleted_when_loaded(self):
        conversation_id = uuid4()
        self.records[conversation_id] = PlaygroundConversationRecord(
            conversation_id=conversation_id,
            messages=[{"role": "user", "content": "expired"}],
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        result = PlaygroundConversations(self.session_factory).load(
            str(conversation_id)
        )

        self.assertIsNone(result)
        self.assertNotIn(conversation_id, self.records)


if __name__ == "__main__":
    unittest.main()
