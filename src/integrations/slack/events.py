# pyright: reportAttributeAccessIssue=false

import hashlib
import logging
import re
import time
from collections import OrderedDict

from slack_sdk.socket_mode.request import SocketModeRequest

logger = logging.getLogger(__name__)
_BOT_REQUEST_DEDUP_TTL_SECONDS = 24 * 60 * 60


def _mention_query(event: dict, bot_id: str, files: list[dict]) -> str | None:
    query = re.sub(
        r"<@" + re.escape(bot_id) + r">\s*", "", str(event.get("text") or "")
    ).strip()
    if query:
        return query
    if event.get("thread_ts"):
        return "Investigate the issue described earlier in this Slack thread."
    if files:
        return "Please inspect the file attached to this Slack message and explain what it shows."
    return None


class SlackEventsMixin:
    def _channel_enabled(self, channel_id: str) -> bool:
        return channel_id not in self.slack_cfg.denied_channel_ids

    def _claim_message(
        self,
        channel_id: str,
        timestamp: str,
        *,
        ttl: float = 600,
        cache: OrderedDict | None = None,
    ) -> bool:
        now = time.monotonic()
        seen = cache if cache is not None else self._seen_messages
        while seen and (now - next(iter(seen.values())) > ttl or len(seen) >= 10000):
            seen.popitem(last=False)
        key = (channel_id, timestamp)
        if key in seen:
            return False
        # Reserve before the next await so concurrent/redelivered events share
        # one investigation. Different replies in a thread have different ts.
        seen[key] = now
        return True

    def _claim_bot_request(
        self, channel_id: str, thread_ts: str, user_id: str, query: str
    ) -> bool:
        if not hasattr(self, "_seen_bot_requests"):
            self._seen_bot_requests = OrderedDict()
        return self._claim_message(
            channel_id,
            _bot_request_key(thread_ts, user_id, query),
            ttl=_BOT_REQUEST_DEDUP_TTL_SECONDS,
            cache=self._seen_bot_requests,
        )

    async def _handle_event(self, req: SocketModeRequest) -> None:
        event = (req.payload or {}).get("event", {})
        event_type = event.get("type", "")
        logger.debug("[slack] events_api event_type=%s", event_type)

        if event_type == "assistant_thread_started":
            await self._handle_assistant_thread_started(event)
        elif event_type == "message" and self._is_assistant_message_event(event):
            await self._handle_assistant_message(event)
        elif event_type == "app_mention":
            await self._handle_app_mention(event)

    async def _handle_app_mention(self, event: dict) -> None:
        if event.get("subtype"):
            return
        channel_id = event.get("channel", "")
        current_ts = event.get("ts", "")
        thread_ts = event.get("thread_ts") or current_ts
        user_id = event.get("user", "")
        if not all((channel_id, current_ts, user_id)):
            return
        if not self._channel_enabled(channel_id):
            logger.debug("[slack] channel disabled channel=%s", channel_id)
            return
        bot_id = await self._get_bot_user_id()
        if not bot_id:
            logger.error("[slack] bot identity unavailable; cannot process mention")
            return
        if bot_id and user_id == bot_id:
            return
        files = event.get("files") if isinstance(event.get("files"), list) else []
        query = _mention_query(event, bot_id, files)
        if query is None:
            return
        if event.get("bot_id") or event.get("bot_profile"):
            if not self._claim_bot_request(channel_id, thread_ts, user_id, query):
                logger.info(
                    "[slack] ignored repeated bot request channel=%s thread=%s user=%s",
                    channel_id,
                    thread_ts,
                    user_id,
                )
                return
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
            files=files,
        )


def _bot_request_key(thread_ts: str, user_id: str, query: str) -> str:
    normalized = " ".join(query.casefold().split())
    fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"bot-request:{thread_ts}:{user_id}:{fingerprint}"
