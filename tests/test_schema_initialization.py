import re
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from src.db.database import initialize_postgres_schema


class SchemaInitializationTests(unittest.TestCase):
    def test_bundled_schema_is_additive_and_creates_required_learning_table(self):
        root = Path(__file__).resolve().parents[1]
        sql = (root / "schema.sql").read_text()
        self.assertIn("CREATE TABLE IF NOT EXISTS agent_memories", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS online_learning_controls", sql)
        self.assertIn("VALUES ('tool_evolution', TRUE)", sql)
        self.assertNotRegex(
            sql,
            re.compile(
                r"^\s*(DROP|ALTER|DELETE|TRUNCATE)\b", re.MULTILINE | re.IGNORECASE
            ),
        )
        for name in ("Dockerfile", "Dockerfile.local"):
            self.assertIn(
                "COPY --chown=1000:1000 schema.sql /app/schema.sql",
                (root / name).read_text(),
            )

    def test_schema_executes_in_transaction_after_cross_pod_lock(self):
        engine = MagicMock()
        connection = engine.begin.return_value.__enter__.return_value
        cursor = connection.connection.driver_connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = None
        initialize_postgres_schema(engine)
        connection.exec_driver_sql.assert_called_once_with(
            "SELECT pg_advisory_xact_lock(33954001)"
        )
        calls = cursor.execute.call_args_list
        self.assertIn("CREATE TABLE IF NOT EXISTS agent_memories", calls[0].args[0])
        self.assertIn(
            "CREATE TABLE IF NOT EXISTS online_learning_controls", calls[0].args[0]
        )
        self.assertIn("SELECT 1 FROM schema_migrations", calls[1].args[0])
        self.assertIn("ADD COLUMN IF NOT EXISTS control_action", calls[2].args[0])
        self.assertIn("INSERT INTO schema_migrations", calls[3].args[0])
        self.assertEqual(calls[1].args[1], ("0001_async_job_control_action",))
        self.assertEqual(calls[0].kwargs, {"prepare": False})
        self.assertEqual(calls[2].kwargs, {"prepare": False})
        engine.begin.return_value.__exit__.assert_called_once()

    def test_missing_schema_bundle_fails_before_connecting(self):
        engine = Mock()
        with patch(
            "src.db.database.Path.read_text",
            side_effect=FileNotFoundError("missing schema.sql"),
        ):
            with self.assertRaises(FileNotFoundError):
                initialize_postgres_schema(engine)
        engine.begin.assert_not_called()
