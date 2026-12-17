import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.api.playground_conversations import PlaygroundConversations
from src.db.models import PlaygroundConversationRecord


class FakeExecuteResult:
    def __init__(self, row=None):
        self._row = row

    def one_or_none(self):
        return self._row


class FakeSession:
    def __init__(self, records, commit_counter=None):
        self.records = records
        self.commit_counter = commit_counter

    def get(self, model, key):
        if model is PlaygroundConversationRecord:
            return self.records.get(key)
        return None

    def add(self, record):
        self.records[record.conversation_id] = record

    def execute(self, statement):
        # Support single-query load_stores(conversation_id)
        params = getattr(statement, "compile", lambda: None)()
        if params is not None and hasattr(params, "params"):
            for val in params.params.values():
                if val in self.records:
                    rec = self.records[val]
                    return FakeExecuteResult(
                        (rec.secret_clipboard_blob, rec.evidence_store_blob)
                    )
        return FakeExecuteResult(None)

    def commit(self):
        if self.commit_counter is not None:
            self.commit_counter[0] += 1

    def rollback(self):
        return None

    def delete(self, record):
        self.records.pop(record.conversation_id, None)

    def close(self):
        return None


class PlaygroundConversationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.records = {}
        self.commits = [0]
        self.session_factory = lambda: FakeSession(self.records, self.commits)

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

    def test_atomic_save_commits_messages_and_stores_in_one_transaction(self):
        conversation_id = str(uuid4())
        messages = [{"role": "user", "content": "check latency"}]
        store = PlaygroundConversations(self.session_factory)
        store._last_cleanup = 1e18

        store.save(
            conversation_id,
            messages,
            secret_clipboard_blob="v1:encrypted_clip",
            evidence_store_blob='{"version":2,"entries":{}}',
        )

        self.assertEqual(self.commits[0], 1)
        self.assertEqual(store.load(conversation_id), messages)
        self.assertEqual(
            store.load_stores(conversation_id),
            ("v1:encrypted_clip", '{"version":2,"entries":{}}'),
        )

        # Partial store update must not clobber existing messages or other blobs
        store.save(conversation_id, secret_clipboard_blob="v1:updated_clip")
        self.assertEqual(self.commits[0], 2)
        self.assertEqual(store.load(conversation_id), messages)
        self.assertEqual(
            store.load_stores(conversation_id),
            ("v1:updated_clip", '{"version":2,"entries":{}}'),
        )

    def test_in_memory_mode_persists_messages_and_stores_together(self):
        conversation_id = str(uuid4())
        messages = [{"role": "user", "content": "hello"}]
        store = PlaygroundConversations(session_factory=None)

        store.save(
            conversation_id,
            messages,
            secret_clipboard_blob="v1:mem_clip",
            evidence_store_blob='{"version":2,"entries":{"k":{"payload":"v"}}}',
        )

        self.assertEqual(store.load(conversation_id), messages)
        self.assertEqual(
            store.load_stores(conversation_id),
            ("v1:mem_clip", '{"version":2,"entries":{"k":{"payload":"v"}}}'),
        )


if __name__ == "__main__":
    unittest.main()
