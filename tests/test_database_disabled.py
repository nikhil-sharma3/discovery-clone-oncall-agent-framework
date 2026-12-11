import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.agents.db_registry import DBRegistry
from src.agents.query_result import QueryResult
from src.agents.tools.knowledge_tools import create_knowledge_tools
from src.api.app import create_app
from src.config import Config, PostgresConfig
from src.integrations.slack.client import SlackClient
from src.services.disabled_persistence import DisabledAuditLog, DisabledRateLimiter
from tests.config_support import settings_env


class DatabaseDisabledTests(unittest.TestCase):
    def test_config_defaults_disable_db_even_with_leftover_credentials(self):
        with settings_env(
            {
                "POSTGRES_HOST": "unreachable",
                "POSTGRES_PORT": "invalid",
                "NATIVE_SQL_HOST": "unreachable",
            },
            clear=True,
        ):
            config = Config.load()
        self.assertFalse(config.database_enabled)
        self.assertIsNone(config.postgres)
        self.assertEqual(config.databases, [])

    def test_explicit_opt_in_restores_postgres_configuration(self):
        with settings_env(
            {"DATABASE_ENABLED": "true", "POSTGRES_HOST": "postgres"}, clear=True
        ):
            config = Config.load()
        self.assertTrue(config.database_enabled)
        self.assertEqual(config.postgres.host, "postgres")

    def test_disabled_registry_and_memory_tools_never_initialize_sql(self):
        config = Config(databases=[Mock()], api_port=8080)
        with patch("src.agents.db_registry.SQLExecutor") as sql:
            self.assertEqual(DBRegistry(config).keys(), [])
        sql.assert_not_called()
        self.assertEqual(create_knowledge_tools(None, picker_model_id="test"), [])

    def test_app_queries_and_streaming_work_with_all_persistence_constructors_forbidden(
        self,
    ):
        config = Config(
            databases=[],
            api_port=8080,
            postgres=PostgresConfig("unreachable", 5432, "test", "user", "unused"),
        )
        forbidden = [
            "create_postgres_engine",
            "initialize_postgres_schema",
            "get_session_factory",
            "BifrostEmbeddingFunction",
            "MemoryDbManager",
            "QueryAuditLog",
            "TokenRateLimiter",
        ]
        with ExitStack() as stack:
            mocks = [
                stack.enter_context(
                    patch(
                        "src.api.app." + name,
                        side_effect=AssertionError("must not initialize DB"),
                    )
                )
                for name in forbidden
            ]
            stack.enter_context(
                patch("src.api.app.create_agents_provider", return_value=Mock())
            )
            agent = stack.enter_context(patch("src.api.app.OrchestratorAgent"))
            agent.return_value.process_query.return_value = QueryResult(
                {
                    "response": "DB-free answer",
                    "tool_calls": [],
                    "trace": [],
                    "token_usage": {"total_input_tokens": 12, "total_output_tokens": 0},
                }
            )
            app = create_app(config)
            app.testing = True
            client = app.test_client()
            self.assertIsNone(agent.call_args.kwargs["memory_db"])
            self.assertIsNone(app.services.session_factory)
            self.assertFalse(client.get("/healthz").get_json()["database_enabled"])
            self.assertEqual(
                client.post("/query", json={"question": "test"}).get_json()["response"],
                "DB-free answer",
            )
            stream = client.post(
                "/query/stream", json={"question": "followup"}, buffered=True
            )
            self.assertIn("DB-free answer", stream.get_data(as_text=True))
            self.assertFalse(client.get("/rate-limit/status").get_json()["enabled"])
            for path, method, body in (
                ("/learnings", "GET", None),
                ("/learnings", "POST", {}),
                ("/learnings/example", "PATCH", {"status": "approved"}),
                ("/learnings/example", "DELETE", None),
                ("/feedback", "POST", {"query_id": "test", "rating": True}),
            ):
                with self.subTest(path=path, method=method):
                    response = client.open(path, method=method, json=body)
                    self.assertEqual(response.status_code, 503)
                    self.assertIn("disabled", response.get_json()["error"])
            for mocked in mocks:
                mocked.assert_not_called()

    def test_enabled_mode_requires_postgres_and_still_constructs_persistent_services(
        self,
    ):
        with self.assertRaisesRegex(ValueError, "POSTGRES_HOST"):
            create_app(Config(databases=[], api_port=8080, database_enabled=True))
        config = Config(
            databases=[],
            api_port=8080,
            database_enabled=True,
            postgres=PostgresConfig("postgres", 5432, "test", "user", "unused"),
        )
        with ExitStack() as stack:
            engine = stack.enter_context(patch("src.api.app.create_postgres_engine"))
            initialize = stack.enter_context(
                patch("src.api.app.initialize_postgres_schema")
            )
            stack.enter_context(patch("src.api.app.get_session_factory"))
            stack.enter_context(patch("src.api.app.BifrostEmbeddingFunction"))
            memory = stack.enter_context(patch("src.api.app.MemoryDbManager"))
            audit = stack.enter_context(patch("src.api.app.QueryAuditLog"))
            limiter = stack.enter_context(patch("src.api.app.TokenRateLimiter"))
            stack.enter_context(patch("src.api.app.create_agents_provider"))
            stack.enter_context(patch("src.api.app.OrchestratorAgent"))
            create_app(config)
            initialize.assert_called_once_with(engine.return_value)
            for mocked in (engine, memory, audit, limiter):
                mocked.assert_called_once()

    def test_noop_adapters_do_not_claim_feedback_is_saved_or_limit_queries(self):
        audit, limiter = DisabledAuditLog(), DisabledRateLimiter()
        self.assertFalse(audit.record(query_id="test")["persisted"])
        with self.assertRaisesRegex(RuntimeError, "disabled"):
            audit.record_feedback("test", True)
        self.assertTrue(limiter.can_accept_request(999999999)[0])
        self.assertFalse(limiter.record_tokens(123)["storage_enabled"])


class SlackDatabaseDisabledTests(unittest.IsolatedAsyncioTestCase):
    async def test_slack_does_not_offer_nonpersistent_feedback_buttons(self):
        bot = SlackClient.__new__(SlackClient)
        bot.services = SimpleNamespace(audit_log=DisabledAuditLog())
        bot._webclient = Mock()
        await bot._post_feedback_prompt("channel", "thread", "query")
        bot._webclient.chat_postMessage.assert_not_called()
