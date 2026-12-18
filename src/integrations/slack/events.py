# pyright: reportAttributeAccessIssue=false

import hashlib
import logging
import re
import time
from collections import OrderedDict

from slack_sdk.socket_mode.request import SocketModeRequest
from src.agents.team_router import TeamRouter
from src.agents.team_config import configured_oncall_bot_teams, configured_teams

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

    def _configured_oncall_bots(self) -> dict[str, str]:
        """Return configured team hand-off bots, retaining the legacy identity setting."""
        bots = configured_oncall_bot_teams()
        legacy_identity_bot = self.slack_cfg.identity_oncall_bot_user_id
        if legacy_identity_bot:
            bots[legacy_identity_bot] = "identity"
        return bots

    async def _recover_thread_team(
        self, channel_id: str, thread_ts: str, router: TeamRouter
    ) -> str | None:
        """Recover a trusted hand-off after an application restart.

        The in-process cache handles the usual path. When it is empty, inspect
        Slack's canonical thread history and accept a routing marker only from
        a configured team's immutable on-call bot user ID.
        """
        oncall_bots = self._configured_oncall_bots()
        if not oncall_bots:
            return None
        for message in reversed(await self._read_thread(channel_id, thread_ts)):
            if message.get("user") not in oncall_bots:
                continue
            try:
                route = router.route(str(message.get("text") or ""), allow_marker=True)
            except ValueError:
                continue
            if route.source == "slack_marker":
                if oncall_bots.get(message.get("user")) == route.team:
                    return route.team
        return None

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
        raw_files = event.get("files")
        files: list[dict] = (
            [f for f in raw_files if isinstance(f, dict)]
            if isinstance(raw_files, list)
            else []
        )
        query = _mention_query(event, bot_id, files)
        if query is None:
            return
        oncall_bots = self._configured_oncall_bots()
        trusted_team = oncall_bots.get(user_id)
        trusted_team_handoff = trusted_team is not None
        router = getattr(self.services, "team_router", TeamRouter(set(configured_teams())))
        try:
            route = router.route(query, allow_marker=trusted_team_handoff)
        except ValueError as error:
            logger.warning(
                "[slack] rejected team hand-off channel=%s: %s", channel_id, error
            )
            return
        if trusted_team_handoff and route.team != trusted_team:
            logger.warning(
                "[slack] rejected cross-team hand-off channel=%s source_team=%s target_team=%s",
                channel_id,
                trusted_team,
                route.team,
            )
            return
        thread_teams = getattr(self, "_thread_teams", None)
        if thread_teams is None:
            thread_teams = self._thread_teams = OrderedDict()
        thread_key = (channel_id, thread_ts)
        if trusted_team_handoff:
            thread_teams[thread_key] = route.team
        elif thread_key in thread_teams:
            route = router.route(query, requested_team=thread_teams[thread_key])
        elif event.get("thread_ts"):
            recovered_team = await self._recover_thread_team(
                channel_id, thread_ts, router
            )
            if recovered_team:
                thread_teams[thread_key] = recovered_team
                route = router.route(query, requested_team=recovered_team)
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
            query=route.query,
            is_thread_reply=bool(event.get("thread_ts")),
            files=files,
            team=route.team,
            blocks=blocks,
            attachments=attachments,
        )


def _bot_request_key(thread_ts: str, user_id: str, query: str) -> str:
    normalized = " ".join(query.casefold().split())
    fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"bot-request:{thread_ts}:{user_id}:{fingerprint}"
