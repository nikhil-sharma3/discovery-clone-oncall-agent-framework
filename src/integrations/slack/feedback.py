# pyright: reportAttributeAccessIssue=false

import asyncio
import logging

from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.request import SocketModeRequest

logger = logging.getLogger(__name__)

_RATINGS = {"feedback_up": True, "feedback_down": False}
_BUTTONS = (
    ("feedback_up", "👍 Helpful", "primary"),
    ("feedback_down", "👎 Not helpful", None),
)


def _feedback_blocks(query_id: str) -> list[dict]:
    elements = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": text, "emoji": True},
            "action_id": action_id,
            "value": query_id,
            **({"style": style} if style else {}),
        }
        for action_id, text, style in _BUTTONS
    ]
    return [
        {
            "type": "actions",
            "block_id": f"feedback_{query_id}",
            "elements": elements,
        }
    ]


class SlackFeedbackMixin:
    async def _post_feedback_prompt(
        self,
        channel_id: str,
        thread_ts: str,
        query_id: str,
    ) -> None:
        if getattr(getattr(self.services, "audit_log", None), "enabled", True) is False:
            return
        try:
            await asyncio.to_thread(
                self._webclient.chat_postMessage,
                channel=channel_id,
                thread_ts=thread_ts,
                text="Was this helpful?",
                blocks=_feedback_blocks(query_id),
            )
        except SlackApiError as exc:
            logger.warning(
                "[slack] feedback prompt failed query_id=%s: %s", query_id, exc
            )

    async def _handle_interactive(self, req: SocketModeRequest) -> None:  # noqa: C901
        payload = req.payload or {}
        if payload.get("type") != "block_actions":
            return

        action = next(iter(payload.get("actions") or []), {})
        action_id = action.get("action_id", "")
        channel_id = payload.get("channel", {}).get("id", "")
        message_ts = payload.get("message", {}).get("ts", "")
        slack_user_id = payload.get("user", {}).get("id", "")

        if action_id.startswith("clarify_"):
            await self._handle_clarification_action(
                action_id=action_id,
                clarification_id=action.get("value", "").strip(),
                channel_id=channel_id,
                message_ts=message_ts,
                user_id=slack_user_id,
            )
            return

        if action_id not in _RATINGS:
            return
        if getattr(getattr(self.services, "audit_log", None), "enabled", True) is False:
            return

        query_id = action.get("value", "").strip()
        if not query_id:
            return

        rating = _RATINGS[action_id]

        user_email = await self._resolve_user_email(slack_user_id)

        audit_log = self.services.audit_log
        if audit_log:
            try:
                await asyncio.to_thread(
                    audit_log.record_feedback,
                    query_id=query_id,
                    rating=rating,
                    email=user_email,
                )
            except Exception:
                logger.exception("[slack] feedback save failed query_id=%s", query_id)

        if not channel_id or not message_ts:
            logger.warning(
                "[slack] feedback update missing channel or timestamp query_id=%s",
                query_id,
            )
            return

        confirmed_text = (
            "✅ Thanks for your feedback!"
            if rating
            else "Thanks for the feedback — we'll work on improving!"
        )
        try:
            await asyncio.to_thread(
                self._webclient.chat_update,
                channel=channel_id,
                ts=message_ts,
                text=confirmed_text,
                blocks=[
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": confirmed_text},
                    }
                ],
            )
        except SlackApiError as exc:
            logger.warning(
                "[slack] feedback update failed query_id=%s: %s", query_id, exc
            )
