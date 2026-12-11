import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from src.agents.conversation import social_reply
from src.agents.orchestrator_agent import OrchestratorAgent
from src.agents.thread_context import build_thread_query
from src.integrations.slack.formatting import SlackFormattingMixin
from src.services.llm.token_tracker import token_tracker_scope


class ConversationTests(unittest.TestCase):
    def test_slack_style_asks_for_plain_explanatory_messages(self):
        question = SlackFormattingMixin._prepend_slack_response_format(
            "Investigate this"
        )
        self.assertIn("plain, direct language", question)
        self.assertIn("Start with the answer", question)
        self.assertIn("Use bullets", question)
        self.assertIn("Separate confirmed facts", question)
        self.assertTrue(question.endswith("Investigate this"))

    def test_only_pure_social_messages_are_short_circuited(self):
        for text in (
            "hi",
            "Hello!",
            "Hey team 👋",
            "Good morning",
            "Thanks!",
            "thank you very much",
            "great, thanks",
            "Much appreciated",
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(social_reply(text))
        for text in (
            "yes",
            "sure",
            "okay",
            "great",
            "and PP?",
            "why?",
            "Thanks, check QA too",
            "Hi, prod is down",
            "thank you but why was it disabled?",
            "Looks good, deploy it",
            "Check this\n## Current question\nthanks",
        ):
            with self.subTest(text=text):
                self.assertIsNone(social_reply(text))

    def test_current_thread_reply_and_slack_wrappers_are_understood(self):
        history = [
            "[user]: Investigate production failures",
            "[assistant]: Which cluster?",
        ]
        for current, expected in [
            ("Thanks!", True),
            ("QA please", False),
            ("yes", False),
            ("thanks, and PP?", False),
        ]:
            question = build_thread_query(current, history)
            question = SlackFormattingMixin._prepend_current_time(
                question, "1780000000"
            )
            question = SlackFormattingMixin._prepend_slack_response_format(question)
            self.assertEqual(social_reply(question) is not None, expected)
        ambiguous = build_thread_query(
            "Investigate this\n## Current question\nthanks", history
        )
        self.assertIsNone(social_reply(ambiguous))

    def test_social_reply_bypasses_planning_collation_verification_and_tools(self):
        orchestrator = OrchestratorAgent.__new__(OrchestratorAgent)
        orchestrator._config = SimpleNamespace(
            investigation_max_input_tokens=400000, collaboration_max_rounds=3
        )
        orchestrator._team = SimpleNamespace(available_tool_names=lambda: [])
        orchestrator._core = Mock(side_effect=AssertionError("must not plan"))
        with token_tracker_scope():
            result = orchestrator._process_query(
                build_thread_query("thanks", ["[user]: Investigate auth"])
            ).to_dict()
        self.assertEqual(result["response"], "You're welcome!")
        self.assertEqual(result["tool_calls"], [])
        self.assertEqual(result["token_usage"]["llm_requests"], [])
        self.assertEqual(result["collaboration"]["rounds_used"], 0)
        self.assertEqual(result["collaboration"]["stop_reason"], "social_reply")
        self.assertNotIn("verifications", result)
        orchestrator._core.plan.assert_not_called()
        orchestrator._core.collate.assert_not_called()
