"""Small retention batches during existing audit writes; no extra worker or audit rows."""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select

from src.db.models import (
    AgentMemory,
    AsyncJobRecord,
    PlaygroundConversationRecord,
    QueryAuditLogRecord,
    QueryFeedback,
    TokenRateLimitRecord,
)
from src.integrations.repository_diagnostics import repository_diagnostic
from src.settings import setting

logger = logging.getLogger(__name__)
BATCH_SIZE = 500
CLEANUP_INTERVAL_SECONDS = 300


def retention_statements(now):
    audit_days = max(1, min(int(setting("DB_AUDIT_RETENTION_DAYS", "14")), 3650))
    review_days = max(
        1, min(int(setting("LEARNING_REVIEW_RETENTION_DAYS", "30")), 3650)
    )
    tool_memory_days = max(
        1, min(int(setting("TOOL_MEMORY_RETENTION_DAYS", "180")), 3650)
    )
    tool_memory_limit = max(1, int(setting("TOOL_MEMORY_MAX_PER_TOOL", "500")))
    job_ttl = max(1, int(setting("PLAYGROUND_JOB_TTL_SECONDS", "1800")))
    plans = []
    for model, key, filters in (
        (
            QueryFeedback,
            QueryFeedback.id,
            [QueryFeedback.created_at < now - timedelta(days=audit_days)],
        ),
        (
            QueryAuditLogRecord,
            QueryAuditLogRecord.query_id,
            [QueryAuditLogRecord.created_at < now - timedelta(days=audit_days)],
        ),
        (
            AgentMemory,
            AgentMemory.memory_id,
            [
                AgentMemory.created_at < now - timedelta(days=review_days),
                AgentMemory.memory_type == "knowledge",
                AgentMemory.metadata_json["status"].astext.in_(["pending", "rejected"]),
            ],
        ),
        (
            AgentMemory,
            AgentMemory.memory_id,
            [
                AgentMemory.memory_type == "tool",
                AgentMemory.created_at < now - timedelta(days=tool_memory_days),
            ],
        ),
        (
            PlaygroundConversationRecord,
            PlaygroundConversationRecord.conversation_id,
            [PlaygroundConversationRecord.expires_at <= now],
        ),
        (
            AsyncJobRecord,
            AsyncJobRecord.job_id,
            [
                AsyncJobRecord.finished_at.is_not(None),
                AsyncJobRecord.finished_at < now - timedelta(seconds=job_ttl),
            ],
        ),
        (
            TokenRateLimitRecord,
            TokenRateLimitRecord.id,
            [TokenRateLimitRecord.created_at <= now - timedelta(hours=1)],
        ),
    ):
        candidates = (
            select(key)
            .where(*filters)
            .order_by(model.created_at)
            .limit(BATCH_SIZE)
            .with_for_update(skip_locked=True)
        )
        plans.append(
            delete(model)
            .where(key.in_(candidates))
            .execution_options(synchronize_session=False)
        )

    ranked_tool_memories = (
        select(
            AgentMemory.memory_id.label("memory_id"),
            func.row_number()
            .over(
                partition_by=(AgentMemory.database_key, AgentMemory.tool_name),
                order_by=(AgentMemory.created_at.desc(), AgentMemory.memory_id.desc()),
            )
            .label("row_number"),
        )
        .where(AgentMemory.memory_type == "tool", AgentMemory.success.is_(True))
        .subquery()
    )
    excess_tool_memories = (
        select(ranked_tool_memories.c.memory_id)
        .where(ranked_tool_memories.c.row_number > tool_memory_limit)
        .limit(BATCH_SIZE)
    )
    plans.append(
        delete(AgentMemory)
        .where(AgentMemory.memory_id.in_(excess_tool_memories))
        .execution_options(synchronize_session=False)
    )
    return plans


class PersistenceMaintenance:
    def __init__(self):
        self._next_run = 0
        self._lock = threading.Lock()

    def run_if_due(self, session):
        if time.monotonic() < self._next_run or not self._lock.acquire(blocking=False):
            return
        try:
            started_at = time.monotonic()
            if started_at < self._next_run:
                return
            lock_acquired = session.scalar(
                select(func.pg_try_advisory_xact_lock(33954003))
            )
            if not lock_acquired:
                self._next_run = started_at + CLEANUP_INTERVAL_SECONDS
                return
            # Keep a failed cleanup from poisoning the actual audit write.
            with session.begin_nested():
                for statement in retention_statements(datetime.now(timezone.utc)):
                    session.execute(statement)
            self._next_run = time.monotonic() + CLEANUP_INTERVAL_SECONDS
        except Exception as error:
            self._next_run = time.monotonic() + CLEANUP_INTERVAL_SECONDS
            logger.warning(
                "Persistence retention batch failed (%s): %s; audit write will continue",
                type(error).__name__,
                repository_diagnostic(str(error), max_chars=500),
            )
        finally:
            self._lock.release()
