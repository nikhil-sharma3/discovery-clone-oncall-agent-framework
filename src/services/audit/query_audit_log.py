"""Query audit log with PostgreSQL persistence."""

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import Integer, case, cast, func, or_, select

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
            cache_creation_input_tokens = int(
                token_usage.get("total_cache_creation_input_tokens", 0) or 0
            )
            cache_read_input_tokens = int(
                token_usage.get("total_cache_read_input_tokens", 0) or 0
            )
            requests = token_usage.get("llm_requests", []) or []
            selected = (
                requests if len(requests) <= 100 else requests[:50] + requests[-50:]
            )
            summaries = [
                {
                    key: call.get(key)
                    for key in (
                        "service",
                        "model",
                        "response_id",
                        "raw_usage",
                        "status",
                    )
                }
                for call in selected
            ]
            compact_calls, audit_info = compact_tool_calls(tool_calls or [], mode="off")
            for call in compact_calls:
                call["tool"] = bounded_text(call.get("tool"), 160)
            metadata = storage_metadata(
                {
                    "llm_requests": summaries,
                    "llm_requests_total": len(requests),
                    "total_input_tokens": int(
                        token_usage.get("total_input_tokens", 0) or 0
                    ),
                    "total_output_tokens": int(
                        token_usage.get("total_output_tokens", 0) or 0
                    ),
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
            logger.exception(
                "[audit_log] failed to record feedback for query_id=%s", query_id
            )
            raise
        finally:
            session.close()

    def historical_learning_prefill_counts(
        self, *, before: datetime | None = None
    ) -> dict[str, int]:
        """Count retained investigation rows and those eligible for prefill."""
        session = self.session_factory()
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(minutes=30)).isoformat(timespec="seconds")
        tools = QueryAuditLogRecord.metadata_json["tool_calls"]
        tool_array = case(
            (func.jsonb_typeof(tools) == "array", tools),
            else_=func.jsonb_build_array(),
        )
        status = QueryAuditLogRecord.metadata_json["learning_prefill"]["status"].astext
        attempts = cast(
            QueryAuditLogRecord.metadata_json["learning_prefill"]["attempts"].astext,
            Integer,
        )
        before_filter = (
            QueryAuditLogRecord.created_at <= before if before is not None else True
        )
        try:
            retained = (
                session.scalar(
                    select(func.count()).where(
                        func.jsonb_array_length(tool_array) > 0,
                        before_filter,
                    )
                )
                or 0
            )
            eligible = (
                session.scalar(
                    select(func.count()).where(
                        func.jsonb_array_length(tool_array) > 0,
                        before_filter,
                        or_(
                            status.is_(None),
                            status == "deferred",
                            (status == "failed") & (func.coalesce(attempts, 0) < 3),
                            (status == "processing")
                            & (
                                QueryAuditLogRecord.metadata_json["learning_prefill"][
                                    "last_attempt_at"
                                ].astext
                                < cutoff
                            )
                            & (func.coalesce(attempts, 0) < 3),
                        ),
                    )
                )
                or 0
            )
            return {"retained": int(retained), "eligible": int(eligible)}
        finally:
            session.close()

    def claim_historical_learning_prefill(
        self, *, job_started_at: str, job_id: str
    ) -> dict | None:
        """Atomically claim one historical audit row for a prefill job."""
        session = self.session_factory()
        now = datetime.now(timezone.utc)
        stale_before = (now - timedelta(minutes=30)).isoformat(timespec="seconds")
        cutoff = datetime.fromisoformat(job_started_at)
        tools = QueryAuditLogRecord.metadata_json["tool_calls"]
        tool_array = case(
            (func.jsonb_typeof(tools) == "array", tools),
            else_=func.jsonb_build_array(),
        )
        status = QueryAuditLogRecord.metadata_json["learning_prefill"]["status"].astext
        attempts = cast(
            QueryAuditLogRecord.metadata_json["learning_prefill"]["attempts"].astext,
            Integer,
        )
        last_attempt = QueryAuditLogRecord.metadata_json["learning_prefill"][
            "last_attempt_at"
        ].astext
        eligible = or_(
            status.is_(None),
            status == "deferred",
            (status == "failed")
            & (func.coalesce(attempts, 0) < 3)
            & (last_attempt < job_started_at),
            (status == "processing")
            & (
                (
                    QueryAuditLogRecord.metadata_json["learning_prefill"][
                        "job_id"
                    ].astext
                    == job_id
                )
                | ((last_attempt < stale_before) & (func.coalesce(attempts, 0) < 3))
            ),
        )
        try:
            with session.begin():
                row = session.execute(
                    select(QueryAuditLogRecord)
                    .where(
                        func.jsonb_array_length(tool_array) > 0,
                        QueryAuditLogRecord.created_at <= cutoff,
                        eligible,
                    )
                    .order_by(
                        QueryAuditLogRecord.created_at,
                        QueryAuditLogRecord.query_id,
                    )
                    .with_for_update(skip_locked=True)
                    .limit(1)
                ).scalar_one_or_none()
                if row is None:
                    return None
                metadata = dict(row.metadata_json or {})
                state = dict(metadata.get("learning_prefill") or {})
                state.update(
                    status="processing",
                    attempts=int(state.get("attempts", 0)) + 1,
                    last_attempt_at=now.isoformat(timespec="seconds"),
                    job_id=job_id,
                )
                metadata["learning_prefill"] = state
                row.metadata_json = metadata
                return {
                    "query_id": str(row.query_id),
                    "created_at": row.created_at.isoformat()
                    if row.created_at
                    else None,
                    "question": row.question or "",
                    "response": row.response or "",
                    "tool_calls": metadata.get("tool_calls") or [],
                }
        finally:
            session.close()

    def defer_historical_learning_prefill(self, query_id: str) -> None:
        """Release a claimed audit row when the hourly token budget is reached."""
        session = self.session_factory()
        try:
            with session.begin():
                row = session.execute(
                    select(QueryAuditLogRecord)
                    .where(QueryAuditLogRecord.query_id == query_id)
                    .with_for_update()
                ).scalar_one_or_none()
                if row is None:
                    return
                metadata = dict(row.metadata_json or {})
                state = dict(metadata.get("learning_prefill") or {})
                state["status"] = "deferred"
                state["updated_at"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                state.pop("job_id", None)
                metadata["learning_prefill"] = state
                row.metadata_json = metadata
        finally:
            session.close()

    def defer_historical_learning_prefill_for_job(self, job_id: str) -> int:
        """Release audit claims left behind when a durable prefill job is paused."""
        session = self.session_factory()
        released = 0
        try:
            with session.begin():
                rows = session.execute(
                    select(QueryAuditLogRecord)
                    .where(
                        QueryAuditLogRecord.metadata_json["learning_prefill"][
                            "job_id"
                        ].astext
                        == job_id
                    )
                    .with_for_update()
                ).scalars()
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                for row in rows:
                    metadata = dict(row.metadata_json or {})
                    state = dict(metadata.get("learning_prefill") or {})
                    if state.get("status") != "processing":
                        continue
                    state.update(status="deferred", updated_at=now)
                    state.pop("job_id", None)
                    metadata["learning_prefill"] = state
                    row.metadata_json = metadata
                    released += 1
            return released
        finally:
            session.close()

    def finish_historical_learning_prefill(
        self, query_id: str, *, result: dict, error: str | None = None
    ) -> None:
        session = self.session_factory()
        try:
            with session.begin():
                row = session.execute(
                    select(QueryAuditLogRecord)
                    .where(QueryAuditLogRecord.query_id == query_id)
                    .with_for_update()
                ).scalar_one_or_none()
                if row is None:
                    return
                metadata = dict(row.metadata_json or {})
                state = dict(metadata.get("learning_prefill") or {})
                state.update(
                    status="failed" if error else "complete",
                    finished_at=datetime.now(timezone.utc).isoformat(
                        timespec="seconds"
                    ),
                    result={
                        key: value
                        for key, value in result.items()
                        if key in {"outcome", "saved", "approved"}
                    },
                )
                state.pop("job_id", None)
                if error:
                    state["error"] = str(error)[:300]
                else:
                    state.pop("error", None)
                metadata["learning_prefill"] = state
                row.metadata_json = metadata
        finally:
            session.close()
