# pyright: reportAttributeAccessIssue=false

import logging
import re
import time

from slack_sdk.socket_mode.request import SocketModeRequest

logger = logging.getLogger(__name__)


class SlackEventsMixin:
    def _channel_enabled(self, channel_id: str) -> bool:
        channels = self.slack_cfg.channel_ids
        if not channels:
            # Preserve the existing LD channel switch when an SDK is configured;
            # Slack does not require an unrelated LD SDK key to start replying.
            ld = self.services.launchdarkly
            channels = ld.get_enabled_channel_ids() if ld.enabled else ["*"]
        return isinstance(channels, list) and (
            "*" in channels or channel_id in channels
        )

    def _claim_message(self, channel_id: str, timestamp: str) -> bool:
        now = time.monotonic()
        seen = self._seen_messages
        while seen and (now - next(iter(seen.values())) > 600 or len(seen) >= 10000):
            seen.popitem(last=False)
        key = (channel_id, timestamp)
        if key in seen:
            return False
        # Reserve before the next await so concurrent/redelivered events share
        # one investigation. Different replies in a thread have different ts.
        seen[key] = now
        return True

    async def _handle_event(self, req: SocketModeRequest) -> None:
        event = (req.payload or {}).get("event", {})
        event_type = event.get("type", "")
        logger.info("[slack] events_api event_type=%s", event_type)

        if event_type == "assistant_thread_started":
            await self._handle_assistant_thread_started(event)
        elif event_type == "message" and self._is_assistant_message_event(event):
            await self._handle_assistant_message(event)
        elif event_type == "app_mention":
            await self._handle_app_mention(event)

    async def _handle_app_mention(self, event: dict) -> None:
        if event.get("bot_id") or event.get("subtype"):
            return
        channel_id = event.get("channel", "")
        current_ts = event.get("ts", "")
        thread_ts = event.get("thread_ts") or current_ts
        user_id = event.get("user", "")
        if not all((channel_id, current_ts, user_id)):
            return
        if not self._channel_enabled(channel_id):
            logger.info("[slack] channel disabled channel=%s", channel_id)
            return
        bot_id = await self._get_bot_user_id()
        if not bot_id:
            logger.error("[slack] bot identity unavailable; cannot process mention")
            return
        if bot_id and user_id == bot_id:
            return
        query = str(event.get("text") or "")
        if bot_id:
            query = re.sub(r"<@" + re.escape(bot_id) + r">\s*", "", query).strip()
        if not query.strip():
            if not event.get("thread_ts"):
                return
            query = "Investigate the issue described earlier in this Slack thread."
        if not self._claim_message(channel_id, current_ts):
            return
        await self._add_reaction(channel_id, current_ts, "acknowledge")
        await self._process_user_query(
            channel_id=channel_id,
            current_ts=current_ts,
            thread_ts=thread_ts,
            user_id=user_id,
            query=query,
            is_thread_reply=bool(event.get("thread_ts")),
        )
