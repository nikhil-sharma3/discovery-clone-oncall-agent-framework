"""Query audit log with PostgreSQL persistence."""

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Integer, case, cast, func, or_, select, true

from src.agents.investigation import failed_call
from src.db.models import QueryAuditLogRecord, QueryFeedback
from src.services.audit.capture import compact_tool_calls
from src.services.audit.storage_summary import bounded_text, storage_metadata
from src.services.llm.token_tracker import capture_debug_value
from src.services.persistence_maintenance import PersistenceMaintenance

logger = logging.getLogger(__name__)


_SECRET_REF_RE = re.compile(r"\{\{secret:[^}]+\}\}")
_MAX_FAILURE_INPUT_BYTES = 384
_MAX_FAILURE_OUTPUT_BYTES = 768
_MAX_TOTAL_FAILURE_BYTES = 16 * 1024
_MAX_SCRUB_INPUT_CHARS = 65_536


def _scrub_audit_text(value: Any) -> str:
    """One-way secret/PII scrubbing before storing text in query_audit_log_records."""
    text = str(value or "")
    if not text:
        return text
    if len(text) > _MAX_SCRUB_INPUT_CHARS:
        text = text[:_MAX_SCRUB_INPUT_CHARS]
    try:
        from src.agents.tools.secret_scratchpad import redact_text_secrets

        tmp_state: dict[str, Any] = {}
        scrubbed = redact_text_secrets(text, tmp_state, prefix="audit")
        return _SECRET_REF_RE.sub("[redacted]", str(scrubbed))
    except Exception:
        logger.debug("[audit_log] secret scrubbing unavailable", exc_info=True)
        return _SECRET_REF_RE.sub("[redacted]", text)


def _scrub_audit_value(value: Any) -> str:
    """Scrub dicts/lists/strings into a single redacted string for DB failure previews."""
    if value is None:
        return ""
    if (
        isinstance(value, dict)
        and value.get("truncated") is True
        and isinstance(value.get("excerpt"), str)
    ):
        return _scrub_audit_text(value["excerpt"])
    if isinstance(value, (dict, list)):
        try:
            from src.agents.tools.secret_scratchpad import redact_sensitive_tree

            tmp_state: dict[str, Any] = {}
            scrubbed_tree = redact_sensitive_tree(value, tmp_state, prefix="audit")
            serialized = json.dumps(scrubbed_tree, ensure_ascii=False, default=str)
            return _SECRET_REF_RE.sub("[redacted]", serialized)
        except Exception:
            logger.debug("[audit_log] tree scrubbing unavailable", exc_info=True)
            return _scrub_audit_text(json.dumps(value, ensure_ascii=False, default=str))
    return _scrub_audit_text(value)


def _attach_scrubbed_failure_previews(
    compact_calls: list[dict[str, Any]], original_calls: list[dict[str, Any]]
) -> int:
    """Preserve bounded, scrubbed input/output excerpts for failed tool calls only."""
    orig_failures = [
        call for call in original_calls if isinstance(call, dict) and failed_call(call)
    ]
    compact_failures = [
        call
        for call in compact_calls
        if isinstance(call, dict) and call.get("success") is False
    ]
    if not orig_failures or len(orig_failures) != len(compact_failures):
        return 0
    used_bytes = 0
    attached = 0
    for orig, compact in zip(orig_failures, compact_failures):
        if used_bytes >= _MAX_TOTAL_FAILURE_BYTES:
            break
        remaining = _MAX_TOTAL_FAILURE_BYTES - used_bytes
        if orig.get("output") is not None and remaining > 0:
            out_cap = min(_MAX_FAILURE_OUTPUT_BYTES, remaining)
            scrubbed_out = bounded_text(_scrub_audit_value(orig.get("output")), out_cap)
            if scrubbed_out:
                compact["output"] = scrubbed_out
                used_bytes += len(scrubbed_out.encode("utf-8"))
                remaining = _MAX_TOTAL_FAILURE_BYTES - used_bytes
                attached += 1
        if orig.get("input") is not None and remaining > 0:
            in_cap = min(_MAX_FAILURE_INPUT_BYTES, remaining)
            scrubbed_in = bounded_text(_scrub_audit_value(orig.get("input")), in_cap)
            if scrubbed_in:
                compact["input"] = scrubbed_in
                used_bytes += len(scrubbed_in.encode("utf-8"))
    return attached


def _compact_audit_capture_summary(audit_capture: dict | None) -> dict[str, Any]:
    if not isinstance(audit_capture, dict):
        return {}
    allowed_keys = (
        "mode",
        "tool_calls_total",
        "tool_calls_shown",
        "tool_failure_calls_total",
        "tool_failure_calls_shown",
        "tool_payload_chars",
        "tool_payload_limit",
        "tool_failure_payload_chars",
        "llm_payload_chars",
        "llm_payload_limit",
        "llm_payload_shortened",
    )
    return {
        key: audit_capture[key]
        for key in allowed_keys
        if key in audit_capture
        and isinstance(audit_capture[key], (str, int, float, bool))
    }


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
        *,
        conversation_id: str | None = None,
        team: str | None = None,
        audit_capture: dict | None = None,
        status: str | None = None,
        error: str | None = None,
    ) -> dict:
        session = self.session_factory()
        try:
            self._maintenance.run_if_due(session)
            safe_usage = token_usage if isinstance(token_usage, dict) else {}
            total_input_tokens = int(safe_usage.get("total_input_tokens", 0) or 0)
            total_output_tokens = int(safe_usage.get("total_output_tokens", 0) or 0)
            cache_creation_input_tokens = int(
                safe_usage.get("total_cache_creation_input_tokens", 0) or 0
            )
            cache_read_input_tokens = int(
                safe_usage.get("total_cache_read_input_tokens", 0) or 0
            )
            raw_cache_pct = safe_usage.get("effective_cache_hit_pct")
            effective_cache_hit_pct = (
                round(float(raw_cache_pct), 1)
                if isinstance(raw_cache_pct, (int, float))
                else (
                    round((cache_read_input_tokens / total_input_tokens) * 100.0, 1)
                    if total_input_tokens > 0
                    else 0.0
                )
            )
            estimated_cost_usd = round(
                float(safe_usage.get("estimated_cost_usd", 0.0) or 0.0), 6
            )
            requests = safe_usage.get("llm_requests", []) or []
            selected = (
                requests if len(requests) <= 100 else requests[:50] + requests[-50:]
            )
            summaries = []
            for call in selected:
                if not isinstance(call, dict):
                    continue
                summary = {
                    key: call.get(key)
                    for key in (
                        "service",
                        "model",
                        "response_id",
                        "raw_usage",
                        "status",
                    )
                }
                for extra_key in ("duration_ms", "estimated_cost_usd", "task_id"):
                    if call.get(extra_key) is not None:
                        summary[extra_key] = call[extra_key]
                if isinstance(call.get("tools_called"), list) and call["tools_called"]:
                    summary["tools_called"] = [
                        name for name in call["tools_called"] if isinstance(name, str)
                    ]
                if call.get("error"):
                    summary["error"] = bounded_text(
                        _scrub_audit_value(call["error"]), 256
                    )
                summaries.append(summary)
            raw_calls = tool_calls or []
            compact_calls, db_audit_info = compact_tool_calls(raw_calls, mode="off")
            for call in compact_calls:
                call["tool"] = bounded_text(call.get("tool"), 160)
                if call.get("input") is None:
                    call.pop("input", None)
                if call.get("output") is None:
                    call.pop("output", None)
            failure_previews = _attach_scrubbed_failure_previews(
                compact_calls, raw_calls
            )
            merged_audit_info = (
                {
                    **_compact_audit_capture_summary(audit_capture),
                    "db_tool_capture_mode": "failures_scrubbed",
                    "db_failure_previews_attached": failure_previews,
                }
                if audit_capture
                else {
                    **db_audit_info,
                    "db_tool_capture_mode": "failures_scrubbed",
                    "db_failure_previews_attached": failure_previews,
                }
            )
            raw_metadata: dict[str, Any] = {
                "llm_requests": summaries,
                "llm_requests_total": len(requests),
                "total_input_tokens": total_input_tokens,
                "total_output_tokens": total_output_tokens,
                "tool_calls": compact_calls,
                "audit_capture": merged_audit_info,
                "verifications": capture_debug_value(verifications or [], 2048),
                "total_cache_creation_input_tokens": cache_creation_input_tokens,
                "total_cache_read_input_tokens": cache_read_input_tokens,
                "effective_cache_hit_pct": effective_cache_hit_pct,
                "estimated_cost_usd": estimated_cost_usd,
            }
            if conversation_id:
                raw_metadata["conversation_id"] = bounded_text(conversation_id, 128)
            if team:
                raw_metadata["team"] = bounded_text(team, 32)
            if status:
                raw_metadata["status"] = bounded_text(status, 32)
            if error:
                raw_metadata["error"] = bounded_text(_scrub_audit_text(error), 300)
            metadata = storage_metadata(raw_metadata)

            safe_email = (
                email.strip()[:256]
                if isinstance(email, str) and email.strip()
                else None
            )
            record = QueryAuditLogRecord(
                query_id=query_id,
                question=bounded_text(_scrub_audit_text(question), 4000),
                response=bounded_text(_scrub_audit_text(response), 12000),
                metadata_json=metadata,
                total_latency_ms=total_latency_ms,
                email=safe_email,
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
            QueryAuditLogRecord.created_at <= before if before is not None else true()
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
        cutoff = datetime.fromisoformat(job_started_at.replace("Z", "+00:00"))
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        job_started_at = cutoff.astimezone(timezone.utc).isoformat(timespec="seconds")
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
