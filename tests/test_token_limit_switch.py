import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from src.services.llm.token_rate_limiter import TokenRateLimiter


class TokenLimitSwitch(unittest.TestCase):
    def test_disabled_limit_accepts_without_reading_usage(self):
        factory = Mock()
        limiter = TokenRateLimiter(factory, enabled=False)
        allowed, usage = limiter.can_accept_request(9_000_000)
        self.assertTrue(allowed)
        self.assertFalse(usage["rate_limit_enabled"])
        factory.assert_not_called()

    def test_enabled_limit_still_rejects_over_budget(self):
        limiter = TokenRateLimiter(Mock(), enabled=True)
        limiter.get_current_usage = Mock(
            return_value={"hourly_limit": 2_000_000, "tokens_used_this_hour": 2_182_773}
        )
        self.assertFalse(limiter.can_accept_request(50)[0])

    def test_usage_is_still_counted_but_never_reported_as_blocked(self):
        limiter = TokenRateLimiter(Mock(), enabled=False)
        session = Mock()
        session.execute.return_value.one.return_value = SimpleNamespace(
            tokens_used=2_182_773, record_count=3, oldest_timestamp=None
        )
        usage = limiter._get_current_usage(session, datetime.now(timezone.utc))
        self.assertEqual(usage["tokens_used_this_hour"], 2_182_773)
        self.assertFalse(usage["is_at_limit"])
        self.assertIsNone(usage["hourly_limit"])


if __name__ == "__main__":
    unittest.main()
