"""Explicit no-storage adapters for deployments without a database."""


class DisabledMemoryManager:
    def get(self):
        return None


class DisabledAuditLog:
    enabled = False

    def record(self, **kwargs) -> dict:
        return {"query_id": kwargs.get("query_id"), "persisted": False}

    def record_feedback(self, *args, **kwargs) -> None:
        raise RuntimeError("Database is disabled; feedback cannot be persisted.")


class DisabledRateLimiter:
    enabled = False

    def get_current_usage(self) -> dict:
        return {
            "rate_limit_enabled": False,
            "storage_enabled": False,
            "hourly_limit": 0,
            "tokens_used_this_hour": 0,
            "tokens_remaining": 0,
            "percent_used": 0,
            "request_count_this_hour": 0,
            "is_at_limit": False,
            "reset_in_seconds": 0,
        }

    def can_accept_request(self, _input_tokens: int) -> tuple[bool, dict]:
        return True, self.get_current_usage()

    def record_tokens(self, _input_tokens: int) -> dict:
        return self.get_current_usage()
