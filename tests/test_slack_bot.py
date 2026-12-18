import asyncio
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from src.agents.query_result import QueryResult
from src.config import Config, SlackConfig
from src.integrations.slack.client import SlackClient
from tests.config_support import settings_env


def client(denied_channels=None) -> Any:
    bot: Any = SlackClient.__new__(SlackClient)
    bot.slack_cfg = SlackConfig("test-app", "test-bot", denied_channels or [])
    bot.services = SimpleNamespace(
        rate_limiter=SimpleNamespace(
            get_current_usage=Mock(return_value={"is_at_limit": False})
        ),
    )
    bot._seen_messages = OrderedDict()
    bot._get_bot_user_id = AsyncMock(return_value="UBOT")
    bot._add_reaction = AsyncMock()
    bot._process_user_query = AsyncMock()
    bot._read_thread = AsyncMock(return_value=[])
    return bot


def mention(text="<@UBOT> Check PComp", **changes):
    return {
        "type": "app_mention",
        "user": "UALICE",
        "channel": "CONE",
        "ts": "100.1",
        "text": text,
        **changes,
    }


class SlackBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_clarification_posts_plain_request_with_framework_mention(self):
        bot = client()
        bot._reply_in_thread = AsyncMock(return_value="101.2")
        bot._remember_thread_note = Mock()
        bot._record_audit_and_tokens = AsyncMock(return_value="query-id")

        await bot._post_clarification_prompt(
            channel_id="CONE",
            thread_ts="101.1",
            user_id="UALICE",
            query="Investigate the issue",
            result={
                "needs_clarification": True,
                "question": "Please share the [request](https://example.org).",
            },
            user_email=None,
        )

        post = bot._reply_in_thread.await_args.kwargs
        self.assertEqual(post["thread_ts"], "101.1")
        self.assertIn("<https://example.org|request>", post["text"])
        self.assertIn("tag <@UBOT>", post["text"])
        self.assertNotIn("blocks", post)
        self.assertNotIn("CORE button", post["text"])

    async def test_bot_mention_routes_once_and_preserves_other_people(self):
        bot = client()
        await bot._handle_event(
            SimpleNamespace(
                payload={"event": mention("<@UBOT> ask <@UBOB> about PComp")}
            )
        )
        bot._process_user_query.assert_awaited_once()
        args = bot._process_user_query.call_args.kwargs
        self.assertEqual(args["query"], "ask <@UBOB> about PComp")
        self.assertEqual(args["thread_ts"], "100.1")
        self.assertFalse(args["is_thread_reply"])

    async def test_mention_from_another_bot_is_processed(self):
        bot = client()
        await bot._handle_app_mention(mention(user="UBOT_OTHER", bot_id="BOTHER"))
        bot._process_user_query.assert_awaited_once()
        self.assertEqual(
            bot._process_user_query.call_args.kwargs["user_id"], "UBOT_OTHER"
        )

    async def test_trusted_identity_oncall_handoff_selects_identity_planner(self):
        bot = client()
        bot.slack_cfg = SlackConfig(
            "test-app", "test-bot", [], identity_oncall_bot_user_id="UIDENTITY"
        )

        await bot._handle_app_mention(
            mention(
                "<@UBOT> [[oncall-team:identity]] Please investigate session failures",
                user="UIDENTITY",
                bot_id="BIDENTITY",
            )
        )

        args = bot._process_user_query.call_args.kwargs
        self.assertEqual(args["team"], "identity")
        self.assertNotIn("[[oncall-team", args["query"])

    async def test_identity_thread_route_is_recovered_after_restart(self):
        bot = client()
        bot.slack_cfg = SlackConfig(
            "test-app", "test-bot", [], identity_oncall_bot_user_id="UIDENTITY"
        )
        bot._read_thread = AsyncMock(
            return_value=[
                {
                    "ts": "99.1",
                    "user": "UIDENTITY",
                    "bot_id": "BIDENTITY",
                    "text": (
                        "<@UBOT> [[oncall-team:identity]] Investigate session failures"
                    ),
                }
            ]
        )

        await bot._handle_app_mention(
            mention("<@UBOT> Any update?", ts="99.2", thread_ts="99.0")
        )

        args = bot._process_user_query.call_args.kwargs
        self.assertEqual(args["team"], "identity")
        bot._read_thread.assert_awaited_once_with("CONE", "99.0")

    async def test_untrusted_thread_marker_does_not_select_identity_planner(self):
        bot = client()
        bot.slack_cfg = SlackConfig(
            "test-app", "test-bot", [], identity_oncall_bot_user_id="UIDENTITY"
        )
        bot._read_thread = AsyncMock(
            return_value=[
                {
                    "ts": "99.1",
                    "user": "UALICE",
                    "text": "[[oncall-team:identity]] Investigate session failures",
                }
            ]
        )

        await bot._handle_app_mention(
            mention("<@UBOT> Any update?", ts="99.2", thread_ts="99.0")
        )

        self.assertEqual(bot._process_user_query.call_args.kwargs["team"], "core")

    async def test_untrusted_identity_marker_is_rejected(self):
        bot = client()
        await bot._handle_app_mention(
            mention("<@UBOT> [[oncall-team:identity]] Please investigate")
        )

        bot._process_user_query.assert_not_awaited()

    async def test_repeated_bot_request_in_one_thread_is_processed_only_once(self):
        bot = client()
        with patch(
            "src.integrations.slack.events.time.monotonic",
            side_effect=[0, 1, 601, 602, 603],
        ):
            await bot._handle_app_mention(
                mention(user="UBOT_OTHER", bot_id="BOTHER", thread_ts="99.0")
            )
            await bot._handle_app_mention(
                mention(
                    user="UBOT_OTHER",
                    bot_id="BOTHER",
                    ts="100.2",
                    thread_ts="99.0",
                )
            )
            self.assertEqual(bot._process_user_query.await_count, 1)
            await bot._handle_app_mention(
                mention(
                    user="UBOT_OTHER",
                    bot_id="BOTHER",
                    ts="100.3",
                    thread_ts="99.1",
                )
            )
        self.assertEqual(bot._process_user_query.await_count, 2)

    async def test_duplicate_deliveries_do_not_start_duplicate_investigations(self):
        bot = client()
        await asyncio.gather(*[bot._handle_app_mention(mention()) for _ in range(5)])
        bot._process_user_query.assert_awaited_once()
        await bot._handle_app_mention(mention(ts="100.2", thread_ts="100.1"))
        self.assertEqual(bot._process_user_query.await_count, 2)
        self.assertTrue(bot._process_user_query.call_args.kwargs["is_thread_reply"])

    async def test_bots_edits_and_unrelated_events_are_ignored(self):
        bot = client()
        for event in [
            mention(user="UBOT"),
            mention(subtype="message_changed"),
            mention(channel=""),
            mention(text="<@UBOT>"),
            {
                "type": "message",
                "user": "UALICE",
                "channel": "CONE",
                "text": "ordinary discussion",
            },
            {
                "type": "message",
                "user": "UALICE",
                "channel": "CONE",
                "text": "<!subteam^SGROUP|@hs-core-on-call>",
            },
        ]:
            await bot._handle_event(SimpleNamespace(payload={"event": event}))
        bot._process_user_query.assert_not_awaited()

    async def test_missing_bot_identity_does_not_burn_an_agent_run(self):
        bot = client()
        bot._get_bot_user_id.return_value = None
        await bot._handle_app_mention(mention())
        bot._process_user_query.assert_not_awaited()

    async def test_tag_only_thread_reply_uses_existing_thread(self):
        bot = client()
        await bot._handle_app_mention(mention("<@UBOT>", thread_ts="99.0"))
        args = bot._process_user_query.call_args.kwargs
        self.assertIn("issue described earlier", args["query"])
        self.assertEqual(args["thread_ts"], "99.0")
        self.assertTrue(args["is_thread_reply"])

    async def test_channel_denylist_blocks_only_listed_channels(self):
        for bot, allowed in [
            (client(), True),
            (client(denied_channels=["COTHER"]), True),
            (client(denied_channels=["CONE"]), False),
        ]:
            await bot._handle_app_mention(mention())
            self.assertEqual(bot._process_user_query.await_count, int(allowed))

    async def test_dm_and_feedback_routing_are_retained(self):
        bot = client()
        event = {
            "type": "message",
            "channel_type": "im",
            "channel": "DONE",
            "ts": "2",
            "user": "UALICE",
            "text": "Check auth",
        }
        bot._set_assistant_status = AsyncMock()
        await bot._handle_event(SimpleNamespace(payload={"event": event}))
        await bot._handle_event(SimpleNamespace(payload={"event": event}))
        bot._process_user_query.assert_awaited_once()
        self.assertTrue(bot._process_user_query.call_args.kwargs["show_context_status"])
        bot._handle_interactive = AsyncMock()
        await bot._handle(
            SimpleNamespace(type="interactive", payload={}, envelope_id="envelope")
        )
        bot._handle_interactive.assert_awaited_once()

    async def test_full_mention_to_thread_reply_pipeline_uses_shared_agent(self):
        bot = client()
        del bot._process_user_query
        bot.agent = SimpleNamespace(
            process_query=Mock(
                return_value=QueryResult(
                    {
                        "response": "**Enabled** [source](https://example.org)",
                        "tool_calls": [],
                    }
                )
            )
        )
        bot._webclient = SimpleNamespace(
            conversations_replies=Mock(
                return_value={
                    "messages": [
                        {"ts": "99", "user": "UALICE", "text": "Original auth issue"}
                    ]
                }
            ),
            chat_postMessage=Mock(return_value={"ok": True}),
        )
        del bot._read_thread
        bot._resolve_user_email = AsyncMock(return_value=None)
        bot._resolve_user_display = AsyncMock(return_value="Alice")
        bot._record_audit_and_tokens = AsyncMock(return_value="query-id")
        bot._post_feedback_prompt = AsyncMock()
        await bot._handle_app_mention(
            mention("<@UBOT> Please investigate", thread_ts="99")
        )
        bot.agent.process_query.assert_called_once()
        query = bot.agent.process_query.call_args.args[0]
        self.assertIn("Original auth issue", query)
        self.assertIn("Please investigate", query)
        self.assertNotIn("<@UBOT>", query)
        self.assertEqual(
            bot.agent.process_query.call_args.kwargs["user_statements"],
            ["Original auth issue", "Please investigate"],
        )
        posted = bot._webclient.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["channel"], "CONE")
        self.assertEqual(posted["thread_ts"], "99")
        self.assertIn("*Enabled*", posted["text"])
        self.assertNotIn("metadata", posted)
        bot._post_feedback_prompt.assert_not_awaited()

    async def test_thread_context_ignores_other_bots_but_keeps_our_replies(self):
        bot = client()
        bot._resolve_user_display = AsyncMock(return_value="Alice")
        history = [
            {
                "ts": "99.1",
                "user": "UBOT_OTHER",
                "bot_id": "BOTHER",
                "text": "Repeated bot request",
            },
            {
                "ts": "99.2",
                "user": "UBOT",
                "bot_id": "BSELF",
                "text": "Our answer",
            },
            {"ts": "99.3", "user": "UALICE", "text": "Use deployment 123"},
        ]

        transcript = await bot._thread_transcript(history)

        self.assertEqual(len(transcript), 2)
        self.assertIn("[assistant]: Our answer", transcript)
        self.assertIn("[user:Alice]: Use deployment 123", transcript)
        self.assertNotIn("Repeated bot request", "\n".join(transcript))

    async def test_dedup_window_expires_without_an_unbounded_cache(self):
        bot = client()
        with patch(
            "src.integrations.slack.events.time.monotonic", side_effect=[0, 10, 601]
        ):
            self.assertTrue(bot._claim_message("C", "1"))
            self.assertFalse(bot._claim_message("C", "1"))
            self.assertTrue(bot._claim_message("C", "1"))


class SlackConfigurationTests(unittest.TestCase):
    def test_current_limits_and_slack_settings_load_without_obsolete_model(self):
        with settings_env(
            {
                "AGENT_MAX_TURNS": "32",
                "SLACK_DENIED_CHANNEL_IDS": "CONE, CTWO",
                "SLACK_BOT_TOKEN": "bot-secret",
                "SLACK_APP_TOKEN": "app-secret",
            },
            clear=True,
        ):
            config = Config.load()
        self.assertEqual(config.agent_max_turns, 32)
        self.assertEqual(config.slack.denied_channel_ids, ["CONE", "CTWO"])
        self.assertEqual(config.slack.identity_oncall_bot_user_id, "U087DE3FTPY")
        self.assertFalse(hasattr(config.llm, "formatting_model_id"))
        self.assertNotIn("bot-secret", repr(config.slack))
        self.assertNotIn("app-secret", repr(config.slack))
