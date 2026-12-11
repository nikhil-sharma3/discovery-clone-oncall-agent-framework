import asyncio
import logging

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

logger = logging.getLogger(__name__)


class SlackUsersMixin:
    _webclient: WebClient
    _user_info_cache: dict[str, dict]
    _user_email_cache: dict[str, str | None]
    _user_display_cache: dict[str, str]

    async def _user_info(self, user_id: str) -> dict:
        cached = self._user_info_cache.get(user_id)
        if cached is not None:
            return cached
        try:
            info = await asyncio.to_thread(self._webclient.users_info, user=user_id)
            user = info.get("user", {}) or {}
            self._user_info_cache[user_id] = user
            return user
        except SlackApiError as error:
            logger.warning("[slack] could not resolve user=%s: %s", user_id, error)
            return {}

    async def _resolve_user_display(self, user_id: str) -> str:
        if not user_id:
            return "user"
        if user_id in self._user_display_cache:
            return self._user_display_cache[user_id]

        user = await self._user_info(user_id)
        profile = user.get("profile", {}) or {}
        display = (
            profile.get("display_name")
            or profile.get("real_name")
            or user.get("real_name")
            or user.get("name")
            or user_id
        )
        self._user_display_cache[user_id] = display
        return display

    async def _resolve_user_email(self, user_id: str) -> str | None:
        if user_id in self._user_email_cache:
            return self._user_email_cache[user_id]
        user = await self._user_info(user_id)
        email = (user.get("profile", {}) or {}).get("email") or None
        self._user_email_cache[user_id] = email
        return email
