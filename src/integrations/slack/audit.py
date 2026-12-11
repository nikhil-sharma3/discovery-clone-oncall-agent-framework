# pyright: reportAttributeAccessIssue=false

import asyncio
import logging
import uuid

logger = logging.getLogger(__name__)

_EMPTY_TOKEN_USAGE = {"total_input_tokens": 0, "total_output_tokens": 0}


def _token_usage(result: dict) -> dict:
    return result.get("token_usage") or _EMPTY_TOKEN_USAGE


class SlackAuditMixin:
    async def _record_audit(
        self,
        query: str,
        result: dict,
        user_email: str | None,
    ) -> str:
        query_id = str(uuid.uuid4())
        audit_log = self.services.audit_log
        if getattr(audit_log, "enabled", True) is False:
            return query_id
        try:
            total_latency_ms = (
                sum((step.get("latency_ms") or 0) for step in result.get("trace", []))
                or None
            )
            await asyncio.to_thread(
                audit_log.record,
                query_id=query_id,
                question=query,
                response=result.get("response", "") or "",
                tool_calls=result.get("tool_calls") or [],
                token_usage=_token_usage(result),
                total_latency_ms=total_latency_ms,
                email=user_email or None,
                verifications=result.get("verifications"),
            )
        except Exception:
            logger.exception("[slack] audit_log record failed query_id=%s", query_id)

        return query_id

    async def _record_audit_and_tokens(
        self,
        query: str,
        result: dict,
        user_email: str | None,
    ) -> str:
        query_id = await self._record_audit(
            query=query,
            result=result,
            user_email=user_email,
        )

        try:
            actual_input_tokens = int(
                _token_usage(result).get("total_input_tokens", 0) or 0
            )
            await asyncio.to_thread(
                self.services.rate_limiter.record_tokens, actual_input_tokens
            )
        except Exception:
            logger.exception("[slack] rate_limiter record failed query_id=%s", query_id)

        return query_id
