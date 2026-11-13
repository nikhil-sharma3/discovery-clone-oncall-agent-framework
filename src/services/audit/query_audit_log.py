"""Query audit log with PostgreSQL persistence."""

import logging

from src.db.models import QueryAuditLogRecord, QueryFeedback
from src.services.audit.capture import compact_tool_calls
from src.services.audit.storage_summary import bounded_text, storage_metadata
from src.services.llm.token_tracker import capture_debug_value
from src.services.persistence_maintenance import PersistenceMaintenance

logger = logging.getLogger(__name__)


class QueryAuditLog:
    def __init__(self, session_factory):
        self.session_factory = session_factory
        self._maintenance = PersistenceMaintenance()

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
            self._maintenance.run_if_due(session)
            cache_creation_input_tokens = int(token_usage.get("total_cache_creation_input_tokens", 0) or 0)
            cache_read_input_tokens = int(token_usage.get("total_cache_read_input_tokens", 0) or 0)
            requests = token_usage.get("llm_requests", []) or []
            selected = requests if len(requests) <= 100 else requests[:50] + requests[-50:]
            summaries = [
                {key: call.get(key) for key in ("service", "model", "response_id", "raw_usage", "status")} for call in selected
            ]
            compact_calls, audit_info = compact_tool_calls(tool_calls or [], mode="off")
            for call in compact_calls:
                call["tool"] = bounded_text(call.get("tool"), 160)
            metadata = storage_metadata(
                {
                    "llm_requests": summaries,
                    "llm_requests_total": len(requests),
                    "total_input_tokens": int(token_usage.get("total_input_tokens", 0) or 0),
                    "total_output_tokens": int(token_usage.get("total_output_tokens", 0) or 0),
                    "tool_calls": compact_calls,
                    "audit_capture": audit_info,
                    "verifications": capture_debug_value(verifications or [], 2048),
                    "total_cache_creation_input_tokens": cache_creation_input_tokens,
                    "total_cache_read_input_tokens": cache_read_input_tokens,
                }
            )

            record = QueryAuditLogRecord(
                query_id=query_id,
                question=bounded_text(question, 2000),
                response=bounded_text(response, 6000),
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
            logger.debug(
                "[audit_log] feedback recorded query_id=%s rating=%s",
                query_id,
                rating,
            )
        except Exception:
            session.rollback()
            logger.exception("[audit_log] failed to record feedback for query_id=%s", query_id)
            raise
        finally:
            session.close()
