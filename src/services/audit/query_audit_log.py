"""Query audit log with PostgreSQL persistence."""

import logging

from src.db.models import QueryAuditLogRecord, QueryFeedback

logger = logging.getLogger(__name__)


class QueryAuditLog:
    def __init__(self, session_factory):
        self.session_factory = session_factory

    def record(
        self,
        query_id: str,
        question: str,
        response: str,
        tool_calls: list[dict],
        token_usage: dict,
        total_latency_ms: float | None,
        email: str | None = None,
        verifications: list[dict] | None = None,
    ) -> dict:
        session = self.session_factory()
        try:
            cache_creation_input_tokens = int(
                token_usage.get("total_cache_creation_input_tokens", 0) or 0
            )
            cache_read_input_tokens = int(
                token_usage.get("total_cache_read_input_tokens", 0) or 0
            )
            metadata = {
                "llm_requests": token_usage.get("llm_requests", []),
                "tool_calls": tool_calls or [],
                "verifications": verifications or [],
                "total_cache_creation_input_tokens": cache_creation_input_tokens,
                "total_cache_read_input_tokens": cache_read_input_tokens,
            }

            record = QueryAuditLogRecord(
                query_id=query_id,
                question=question,
                response=response,
                metadata_json=metadata,
                total_latency_ms=total_latency_ms,
                email=email,
            )
            session.add(record)
            session.commit()

            return {
                "query_id": str(record.query_id),
                "created_at": record.created_at.isoformat(),
                "question": record.question,
                "response": record.response,
                "cache_creation_input_tokens": cache_creation_input_tokens,
                "cache_read_input_tokens": cache_read_input_tokens,
                "metadata": record.metadata_json,
                "total_latency_ms": record.total_latency_ms,
            }
        except Exception:
            session.rollback()
            logger.exception("[audit_log] failed to record query_id=%s", query_id)
            raise
        finally:
            session.close()

    def record_feedback(
        self,
        query_id: str,
        rating: bool,
        email: str | None = None,
    ) -> None:
        session = self.session_factory()
        try:
            feedback = QueryFeedback(
                query_id=str(query_id),
                rating=bool(rating),
                email=email or None,
            )
            session.add(feedback)
            session.commit()
            logger.info(
                "[audit_log] feedback recorded query_id=%s rating=%s email=%s",
                query_id,
                rating,
                email,
            )
        except Exception:
            session.rollback()
            logger.exception(
                "[audit_log] failed to record feedback for query_id=%s", query_id
            )
            raise
        finally:
            session.close()
