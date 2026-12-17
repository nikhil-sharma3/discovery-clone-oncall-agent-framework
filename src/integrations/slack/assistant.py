# pyright: reportAttributeAccessIssue=false

import asyncio
import logging

from slack_sdk.errors import SlackApiError

logger = logging.getLogger(__name__)


class SlackAssistantMixin:
    @staticmethod
    def _is_assistant_message_event(event: dict) -> bool:
        return (
            event.get("channel_type") == "im"
            and event.get("type") == "message"
            and not event.get("subtype")
            and not event.get("bot_id")
            and (bool((event.get("text") or "").strip()) or bool(event.get("files")))
        )

    async def _handle_assistant_thread_started(self, event: dict) -> None:
        assistant_thread = event.get("assistant_thread") or {}
        channel_id = assistant_thread.get("channel_id") or event.get("channel", "")
        thread_ts = (
            assistant_thread.get("thread_ts")
            or event.get("thread_ts")
            or event.get("ts", "")
        )
        if not channel_id or not thread_ts:
            logger.warning("[slack] assistant thread missing channel or timestamp")
            return
        await self._post_assistant_thread_notice(channel_id, thread_ts)

    async def _handle_assistant_message(self, event: dict) -> None:
        channel_id = event.get("channel", "")
        current_ts = event.get("ts", "")
        thread_ts = event.get("thread_ts") or current_ts
        user_id = event.get("user", "")
        query = (event.get("text") or "").strip()
        files = event.get("files") if isinstance(event.get("files"), list) else []
        if not all((channel_id, current_ts, user_id)) or (not query and not files):
            return
        if not query:
            query = "Please inspect the file attached to this Slack message and explain what it shows."
        if not self._claim_message(channel_id, current_ts):
            return

        raw_blocks = event.get("blocks")
        blocks = (
            [b for b in raw_blocks if isinstance(b, dict)]
            if isinstance(raw_blocks, list)
            else None
        )
        raw_attachments = event.get("attachments")
        attachments = (
            [a for a in raw_attachments if isinstance(a, dict)]
            if isinstance(raw_attachments, list)
            else None
        )
        await self._process_user_query(
            channel_id=channel_id,
            current_ts=current_ts,
            thread_ts=thread_ts,
            user_id=user_id,
            query=query,
            is_thread_reply=bool(event.get("thread_ts")),
            show_context_status=True,
            files=files,
            blocks=blocks,
            attachments=attachments,
        )

    async def _set_assistant_status(
        self, channel_id: str, thread_ts: str, status: str
    ) -> None:
        try:
            await asyncio.to_thread(
                self._webclient.assistant_threads_setStatus,
                channel_id=channel_id,
                thread_ts=thread_ts,
                status=status,
            )
        except SlackApiError as exc:
            logger.warning("[slack] failed to set assistant status: %s", exc)

    async def _post_assistant_thread_notice(
        self, channel_id: str, thread_ts: str
    ) -> None:
        text = (
            "Tip: keep this conversation focused on one investigation. "
            "For a different query, start a new conversation so the context stays short. "
            "I will show an approximate chat-context token count while working."
        )
        try:
            await asyncio.to_thread(
                self._webclient.chat_postMessage,
                channel=channel_id,
                thread_ts=thread_ts,
                text=text,
            )
        except SlackApiError as exc:
            logger.warning("[slack] failed to post assistant thread notice: %s", exc)

    @staticmethod
    def _format_token_estimate(tokens: int) -> str:
        if tokens < 1_000:
            return f"~{tokens} tokens"
        if tokens < 10_000:
            return f"~{tokens / 1_000:.1f}k tokens"
        return f"~{round(tokens / 1_000)}k tokens"
