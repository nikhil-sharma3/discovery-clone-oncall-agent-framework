"""Small retention batches during existing audit writes; no extra worker or audit rows."""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from src.db.models import AgentMemory, QueryAuditLogRecord, QueryFeedback
from src.integrations.repository_diagnostics import repository_diagnostic
from src.settings import setting

logger = logging.getLogger(__name__)
BATCH_SIZE = 500


def retention_statements(now):
    audit_days = max(1, min(int(setting("DB_AUDIT_RETENTION_DAYS", "14")), 3650))
    review_days = max(1, min(int(setting("LEARNING_REVIEW_RETENTION_DAYS", "90")), 3650))
    plans = []
    for model, key, filters in (
        (QueryFeedback, QueryFeedback.id, [QueryFeedback.created_at < now - timedelta(days=audit_days)]),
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
    ):
        candidates = select(key).where(*filters).order_by(model.created_at).limit(BATCH_SIZE).with_for_update(skip_locked=True)
        plans.append(delete(model).where(key.in_(candidates)).execution_options(synchronize_session=False))
    return plans


class PersistenceMaintenance:
    def __init__(self):
        self._next_run = 0
        self._lock = threading.Lock()

    def run_if_due(self, session):
        if time.monotonic() < self._next_run or not self._lock.acquire(blocking=False):
            return
        try:
            if time.monotonic() < self._next_run:
                return
            self._next_run = time.monotonic() + 3600
            # Keep a failed cleanup from poisoning the actual audit write.
            with session.begin_nested():
                for statement in retention_statements(datetime.now(timezone.utc)):
                    session.execute(statement)
        except Exception as error:
            logger.warning(
                "Persistence retention batch failed (%s): %s; audit write will continue",
                type(error).__name__,
                repository_diagnostic(str(error), max_chars=500),
            )
        finally:
            self._lock.release()
