"""Global token rate limiter with PostgreSQL persistence."""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Tuple

from sqlalchemy.orm import Session
from sqlalchemy import delete, func, select

from src.db.models import TokenRateLimitRecord

logger = logging.getLogger(__name__)

DEFAULT_HOURLY_LIMIT = 2_000_000


class TokenRateLimiter:
    """Global rate limiter with PostgreSQL sliding window."""

    def __init__(self, session_factory, launchdarkly_service=None, *, enabled=False):
        self.enabled = enabled
        self.session_factory = session_factory
        self.launchdarkly = launchdarkly_service
        logger.info("TokenRateLimiter enforcement=%s", "enabled" if enabled else "disabled")

    def _get_hourly_limit(self) -> int:
        if self.enabled and self.launchdarkly:
            return self.launchdarkly.get_token_limit(default=DEFAULT_HOURLY_LIMIT)
        return DEFAULT_HOURLY_LIMIT

    @staticmethod
    def _cleanup_old_records(session: Session, cutoff_time: datetime) -> None:
        """Delete expired rows as part of an existing write transaction."""
        session.execute(
            delete(TokenRateLimitRecord).where(
                TokenRateLimitRecord.created_at <= cutoff_time
            )
        )

    def _get_current_usage(self, session: Session, now: datetime) -> Dict:
        cutoff_time = now - timedelta(hours=1)

        result = session.execute(
            select(
                func.sum(TokenRateLimitRecord.input_tokens).label("tokens_used"),
                func.count(TokenRateLimitRecord.id).label("record_count"),
                func.min(TokenRateLimitRecord.created_at).label(
                    "oldest_timestamp"
                ),
            ).where(TokenRateLimitRecord.created_at > cutoff_time)
        ).one()

        tokens_used = result.tokens_used or 0
        record_count = result.record_count or 0
        oldest_timestamp = result.oldest_timestamp

        hourly_limit = self._get_hourly_limit()
        tokens_remaining = max(0, hourly_limit - tokens_used)

        reset_in_seconds = 3600
        if oldest_timestamp:
            elapsed = (now - oldest_timestamp).total_seconds()
            reset_in_seconds = max(1, int(3600 - elapsed))

        percent_used = (tokens_used / hourly_limit * 100) if hourly_limit > 0 else 0

        return {
            "rate_limit_enabled": self.enabled,
            "hourly_limit": hourly_limit if self.enabled else None,
            "tokens_used_this_hour": int(tokens_used),
            "tokens_remaining": tokens_remaining if self.enabled else None,
            "percent_used": round(percent_used, 2) if self.enabled else 0,
            "request_count_this_hour": record_count,
            "is_at_limit": self.enabled and tokens_used >= hourly_limit,
            "reset_in_seconds": reset_in_seconds,
        }

    def get_current_usage(self) -> Dict:
        """Read the current window without mutating the database."""
        with self.session_factory() as session:
            return self._get_current_usage(session, datetime.now(timezone.utc))

    def can_accept_request(self, input_tokens: int) -> Tuple[bool, Dict]:
        if not self.enabled:
            return True, {"rate_limit_enabled": False, "is_at_limit": False}
        usage = self.get_current_usage()
        hourly_limit = usage["hourly_limit"]

        tokens_used = usage["tokens_used_this_hour"]
        total_would_be = tokens_used + input_tokens

        is_allowed = total_would_be <= hourly_limit

        return is_allowed, usage

    def record_tokens(self, input_tokens: int) -> Dict:
        with self.session_factory() as session:
            try:
                now = datetime.now(timezone.utc)
                self._cleanup_old_records(session, now - timedelta(hours=1))
                session.add(TokenRateLimitRecord(input_tokens=input_tokens))
                session.flush()
                usage = self._get_current_usage(session, now)
                session.commit()
            except Exception:
                session.rollback()
                logger.exception(
                    "[token_rate_limit] failed to record tokens=%d", input_tokens
                )
                raise

        logger.info(
            "[token_rate_limit] tokens=%d total_this_hour=%d limit=%s",
            input_tokens,
            usage["tokens_used_this_hour"],
            usage["hourly_limit"],
        )
        return usage
