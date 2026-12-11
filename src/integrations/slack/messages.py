"""Slack Messages mixin."""
# pyright: reportAttributeAccessIssue=false

import asyncio
import logging
from typing import Optional

from slack_sdk.errors import SlackApiError

logger = logging.getLogger(__name__)


class SlackMessagesMixin:
    async def _add_reaction(self, channel_id: str, timestamp: str, name: str) -> None:
        if not timestamp:
            return
        try:
            loop = asyncio.get_running_loop()

            def _call():
                return self._webclient.reactions_add(
                    channel=channel_id,
                    timestamp=timestamp,
                    name=name,
                )

            await loop.run_in_executor(None, _call)
        except SlackApiError as e:
            logger.warning("[slack] reactions.add failed name=%s: %s", name, e)

    async def _reply_in_thread(
        self,
        channel_id: str,
        thread_ts: Optional[str],
        text: str,
        user_id: str,
        *,
        blocks: list[dict] | None = None,
    ) -> str | None:
        """Post a reply in a thread. Splits across multiple messages if the
        text exceeds Slack's per-message limit so the full response is always
        delivered (never truncated). When ``blocks`` is provided, posts a
        single message with those blocks (no chunking)."""
        loop = asyncio.get_running_loop()
        if blocks is not None:
            try:

                def _call_blocks():
                    return self._webclient.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts or None,
                        text=text,
                        blocks=blocks,
                    )

                response = await loop.run_in_executor(None, _call_blocks)
                return (
                    response.get("ts") if isinstance(response.get("ts"), str) else None
                )
            except SlackApiError as e:
                logger.error("[slack] failed to post message: %s", e)
            return

        last_ts = None
        for chunk in self._chunk_for_slack(text):
            try:

                def _call(c=chunk):
                    return self._webclient.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts or None,
                        text=c,
                    )

                response = await loop.run_in_executor(None, _call)
                last_ts = (
                    response.get("ts") if isinstance(response.get("ts"), str) else None
                )
            except SlackApiError as e:
                logger.error("[slack] failed to post message: %s", e)
                return

        return last_ts

    @staticmethod
    def _chunk_for_slack(text: str, max_len: int = 38000) -> list[str]:
        if len(text) <= max_len:
            return [text]

        chunks: list[str] = []
        current: list[str] = []
        current_len = 0
        in_code_block = False

        def flush_chunk(reopen_fence: bool) -> None:
            nonlocal current, current_len
            if not current:
                return
            if in_code_block:
                current.append("```")
            chunks.append("\n".join(current))
            current = []
            current_len = 0
            if reopen_fence:
                current.append("```")
                current_len = len("```") + 1

        for line in text.split("\n"):
            line_len = len(line) + 1
            if current_len + line_len > max_len and current:
                flush_chunk(reopen_fence=in_code_block)
            current.append(line)
            current_len += line_len
            if line.lstrip().startswith("```"):
                in_code_block = not in_code_block

        if current:
            chunks.append("\n".join(current))

        return chunks
