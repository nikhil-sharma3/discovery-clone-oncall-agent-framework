"""Slack thread retrieval and context construction."""
# pyright: reportAttributeAccessIssue=false

import asyncio
import logging
import re

from slack_sdk.errors import SlackApiError

from src.agents.thread_context import build_thread_query

logger = logging.getLogger(__name__)

class SlackThreadContextMixin:
    @staticmethod
    def _visible_thread_messages(
        thread_history: list[dict], current_ts: str = ""
    ) -> list[dict]:
        return [
            message
            for message in thread_history
            if not current_ts or message.get("ts") != current_ts
            if isinstance(message.get("text"), str) and message["text"].strip()
        ]

    @classmethod
    def _estimate_thread_context_tokens(
        cls,
        query: str,
        thread_history: list[dict],
        current_ts: str = "",
    ) -> int:
        messages = cls._visible_thread_messages(thread_history, current_ts)
        text = "\n".join([query, *(message["text"].strip() for message in messages)])
        return max(0, (len(text) + 3) // 4)

    async def _get_bot_user_id(self) -> str | None:
        if self._bot_user_id is not None:
            return self._bot_user_id
        try:
            auth = await asyncio.to_thread(self._webclient.auth_test)
            self._bot_user_id = auth.get("user_id")
            logger.info("[slack] resolved bot user id=%s", self._bot_user_id)
        except SlackApiError as exc:
            logger.warning("[slack] auth_test failed: %s", exc)
        return self._bot_user_id

    async def _thread_transcript(
        self, thread_history: list[dict], current_ts: str = ""
    ) -> list[str]:
        bot_id = await self._get_bot_user_id()
        transcript = []
        for message in self._visible_thread_messages(thread_history, current_ts):
            is_bot = bool(message.get("bot_id")) or (
                bot_id and message.get("user") == bot_id
            )
            if is_bot:
                tag = "assistant"
            else:
                display = await self._resolve_user_display(message.get("user", ""))
                tag = f"user:{display}"
            cleaned = message["text"]
            if bot_id:
                cleaned = re.sub(r"<@" + re.escape(bot_id) + r">\s*", "", cleaned)
            cleaned = cleaned.strip()
            transcript.append(f"[{tag}]: {cleaned}")
        return transcript

    async def _build_thread_query(
        self,
        current_query: str,
        thread_history: list[dict],
        current_ts: str = "",
    ) -> str:
        transcript = await self._thread_transcript(thread_history, current_ts)
        return build_thread_query(current_query, transcript)

    async def _read_thread(self, channel_id: str, thread_ts: str) -> list[dict]:
        def _fetch() -> list[dict]:
            response = self._webclient.conversations_replies(
                channel=channel_id,
                ts=thread_ts,
                limit=200,
            )
            pages = [response] if isinstance(response, dict) else response
            return [message for page in pages for message in page.get("messages", [])]

        try:
            messages = await asyncio.to_thread(_fetch)
            logger.info("[slack] read thread messages=%d", len(messages))
            return messages
        except SlackApiError as exc:
            logger.error("[slack] failed to read thread: %s", exc)
            return []
