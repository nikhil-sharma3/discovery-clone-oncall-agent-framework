import asyncio
import os
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from src.agents.query_result import QueryResult
from src.config import Config, SlackConfig
from src.integrations.slack.client import SlackClient


def client(channels=None, ld_enabled=False, ld_channels=None):
    bot = SlackClient.__new__(SlackClient)
    bot.slack_cfg = SlackConfig("test-app", "test-bot", channels or [])
    bot.services = SimpleNamespace(
        launchdarkly=SimpleNamespace(
            enabled=ld_enabled,
            get_enabled_channel_ids=Mock(return_value=ld_channels or []),
        ),
        rate_limiter=SimpleNamespace(
            get_current_usage=Mock(return_value={"is_at_limit": False})
        ),
    )
    bot._seen_messages = OrderedDict()
    bot._get_bot_user_id = AsyncMock(return_value="UBOT")
    bot._add_reaction = AsyncMock()
    bot._process_user_query = AsyncMock()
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
            mention(bot_id="BOTHER"),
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

    async def test_explicit_channel_list_and_legacy_ld_switch(self):
        for bot, allowed in [
            (client(), True),
            (client(channels=["COTHER"]), False),
            (client(ld_enabled=True), False),
            (client(ld_enabled=True, ld_channels=["CONE"]), True),
            (client(channels=["CONE"], ld_enabled=True), True),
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
        posted = bot._webclient.chat_postMessage.call_args.kwargs
        self.assertEqual(posted["channel"], "CONE")
        self.assertEqual(posted["thread_ts"], "99")
        self.assertIn("*Enabled*", posted["text"])
        self.assertNotIn("metadata", posted)
        bot._post_feedback_prompt.assert_awaited_once_with("CONE", "99", "query-id")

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
        with patch.dict(
            os.environ,
            {
                "AGENT_MAX_TURNS": "32",
                "SLACK_CHANNEL_IDS": "CONE, CTWO",
                "SLACK_BOT_TOKEN": "bot-secret",
                "SLACK_APP_TOKEN": "app-secret",
            },
            clear=True,
        ):
            config = Config.load()
        self.assertEqual(config.agent_max_turns, 32)
        self.assertEqual(config.slack.channel_ids, ["CONE", "CTWO"])
        self.assertFalse(hasattr(config.llm, "formatting_model_id"))
        self.assertNotIn("bot-secret", repr(config.slack))
        self.assertNotIn("app-secret", repr(config.slack))
