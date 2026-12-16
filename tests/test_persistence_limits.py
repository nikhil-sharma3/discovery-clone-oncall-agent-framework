import json
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy.dialects import postgresql

from src.services.audit.query_audit_log import QueryAuditLog
from src.services.memory.learning_limits import (
    ExistingLearning,
    fingerprint,
    prepare_learning,
)
from src.services.memory.learning_repository import LearningRepository
from src.services.persistence_maintenance import (
    CLEANUP_INTERVAL_SECONDS,
    PersistenceMaintenance,
    retention_statements,
)
from tests.config_support import settings_env

FACTS = [
    {
        "statement": "The inspected configuration explicitly enables this feature.",
        "evidence": [
            {
                "tool": "repository_read_files",
                "quote": "feature_enabled = true // fixture source excerpt",
                "source": {"repo": "service", "path": "config.go", "ref": "a" * 40},
            }
        ],
    }
]


class LearningStorageLimitsTests(unittest.TestCase):
    def test_full_evidence_is_preserved_but_oversized_proposals_are_rejected(self):
        content, metadata = prepare_learning(
            "Observed configuration",
            FACTS,
            "Configuration checks",
            "agent",
            "debugging",
        )
        self.assertEqual(
            metadata["facts"][0]["evidence"][0]["quote"],
            FACTS[0]["evidence"][0]["quote"],
        )
        self.assertIn(FACTS[0]["statement"], content)
        for title, facts, hint in [
            ("t" * 161, FACTS, ""),
            ("title", FACTS * 4, ""),
            ("title", FACTS, "x" * 301),
        ]:
            with (
                self.subTest(title_size=len(title), facts=len(facts)),
                self.assertRaises(ValueError),
            ):
                prepare_learning(title, facts, hint, "agent", "debugging")
        huge = json.loads(json.dumps(FACTS))
        huge[0]["evidence"][0]["source"]["path"] = "unicode-😀" * 2000
        with self.assertRaisesRegex(ValueError, "12 KiB"):
            prepare_learning("title", huge, "", "agent", "debugging")

    def test_fingerprint_is_scoped_and_does_not_depend_on_fact_order(self):
        other = json.loads(json.dumps(FACTS))
        other[0]["statement"] = "A different explicitly observed configuration fact."
        self.assertEqual(
            fingerprint(FACTS + other, "agent"), fingerprint(other + FACTS, "agent")
        )
        self.assertNotEqual(
            fingerprint(FACTS, "agent"), fingerprint(FACTS, "another-scope")
        )
        changed = json.loads(json.dumps(FACTS))
        changed[0]["evidence"][0]["source"]["ref"] = "b" * 40
        self.assertNotEqual(fingerprint(FACTS, "agent"), fingerprint(changed, "agent"))

    def repository(self, existing=None, pending=0):
        session = Mock()
        session.scalar.return_value = pending
        embed_one = Mock(return_value=[0.0] * 1024)
        repo = LearningRepository.__new__(LearningRepository)
        setattr(repo, "_transaction", lambda: nullcontext(session))
        repo._existing = Mock(return_value=existing)
        repo._embed_one = embed_one
        return repo, session, embed_one

    def test_atomic_duplicate_check_does_not_embed_write_or_reset_approval(self):
        repo, session, embed_one = self.repository(
            {"memory_id": "original", "status": "approved"}
        )
        with self.assertRaises(ExistingLearning) as found:
            repo.save_learning(
                "title", "ignored transcript", "debugging", "agent", facts=FACTS
            )
        self.assertEqual(found.exception.status, "approved")
        embed_one.assert_not_called()
        session.add.assert_not_called()
        sql = str(session.execute.call_args.args[0])
        self.assertIn("pg_advisory_xact_lock", sql)

    def test_full_pending_queue_stops_before_embedding_or_insert(self):
        repo, session, embed_one = self.repository(pending=500)
        with settings_env({"LEARNING_MAX_PENDING": "500"}, clear=True):
            with self.assertRaisesRegex(ValueError, "queue is full"):
                repo.save_learning(
                    "title", "ignored transcript", "debugging", "agent", facts=FACTS
                )
        embed_one.assert_not_called()
        session.add.assert_not_called()


class PersistenceRetentionTests(unittest.TestCase):
    def test_cleanup_is_batched_time_bounded_and_never_selects_approved_knowledge(self):
        with settings_env(
            {"DB_AUDIT_RETENTION_DAYS": "14", "LEARNING_REVIEW_RETENTION_DAYS": "90"},
            clear=True,
        ):
            plans = retention_statements(datetime(2026, 11, 13, tzinfo=timezone.utc))
        sql = [
            str(
                plan.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
            for plan in plans
        ]
        self.assertEqual(len(sql), 8)
        for statement in sql[:7]:
            self.assertIn("LIMIT 500", statement)
            self.assertIn("SKIP LOCKED", statement)
        self.assertIn("2026-10-30", sql[0])
        self.assertIn("2026-08-15", sql[2])
        self.assertIn("'pending', 'rejected'", sql[2])
        self.assertNotIn("'approved'", sql[2])
        self.assertIn("memory_type = 'knowledge'", sql[2])
        self.assertIn("playground_conversations", sql[4])
        self.assertIn("token_rate_limit_records", sql[6])
        self.assertIn("row_number", sql[7])

    def test_cleanup_runs_at_interval_and_failures_are_reported(self):
        maintenance, session = PersistenceMaintenance(), Mock()
        session.begin_nested.return_value = nullcontext(session)
        with patch(
            "src.services.persistence_maintenance.time.monotonic", return_value=100
        ):
            maintenance.run_if_due(session)
            maintenance.run_if_due(session)
        self.assertEqual(session.execute.call_count, 8)
        self.assertEqual(maintenance._next_run, 100 + CLEANUP_INTERVAL_SECONDS)
        maintenance._next_run = 0
        session.begin_nested.side_effect = RuntimeError("fixture")
        with self.assertLogs(
            "src.services.persistence_maintenance", level="WARNING"
        ) as logs:
            maintenance.run_if_due(session)
        self.assertIn("batch failed", logs.output[0])

    def test_audits_keep_usage_but_not_transcripts_and_bound_unicode_storage(self):
        session = Mock()
        session.begin_nested.return_value = nullcontext(session)
        stored = SimpleNamespace(
            query_id="id",
            created_at=SimpleNamespace(isoformat=lambda: "now"),
            question="question",
            response="answer",
            metadata_json={},
            total_latency_ms=1,
        )
        calls = [
            {
                "tool": "repository_read_files",
                "input": "RAW_INPUT" * 10000,
                "output": "RAW_OUTPUT" * 10000,
            }
        ] * 150
        requests = [
            {
                "service": "s" * 1000,
                "model": "m" * 1000,
                "status": "completed",
                "raw_usage": {"input_tokens": 4, "unexpected": "PAYLOAD" * 10000},
                "system_prompt": "PROMPT" * 10000,
            }
        ] * 150
        with patch(
            "src.services.audit.query_audit_log.QueryAuditLogRecord",
            return_value=stored,
        ) as record:
            QueryAuditLog(lambda: session).record(
                "id",
                "😀" * 10000,
                "😀" * 50000,
                calls,
                {"llm_requests": requests, "total_input_tokens": 600},
                1,
            )
        fields = record.call_args.kwargs
        self.assertLessEqual(len(fields["question"].encode()), 4000)
        self.assertLessEqual(len(fields["response"].encode()), 12000)
        serialized = json.dumps(fields["metadata_json"], ensure_ascii=False)
        self.assertLessEqual(len(serialized.encode()), 64 * 1024)
        for raw in ("RAW_INPUT", "RAW_OUTPUT", "PAYLOAD", "PROMPT"):
            self.assertNotIn(raw, serialized)
        self.assertEqual(fields["metadata_json"]["total_input_tokens"], 600)
        self.assertEqual(fields["metadata_json"]["llm_requests_total"], 150)
