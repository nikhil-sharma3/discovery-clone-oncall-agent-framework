"""Durable async work shared across application pods."""

import json
import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from src.db.models import AsyncJobRecord
from src.llm.progress import JobAbortedError, JobCancelToken, bind_cancel_token
from src.services.persistence_maintenance import PersistenceMaintenance

logger = logging.getLogger(__name__)


class JobCapacityError(Exception):
    pass


class JobConflictError(Exception):
    pass


class JobAborted(JobAbortedError):
    """Raised at a cooperative checkpoint after a user aborts a job."""


@dataclass
class QueryJob:
    fingerprint: str = ""
    status: str = "running"
    events: deque = field(default_factory=lambda: deque(maxlen=256))
    sequence: int = 0
    result: dict | None = None
    error: str | None = None
    control_action: str | None = None
    finished_at: float | None = None


class QueryJobs:
    """Persist async job inputs, progress and results; reclaim work after pod loss.

    PostgreSQL-backed jobs are claimed with leases. A replacement pod can reclaim
    work after the prior pod's lease expires. When persistence is disabled, retain
    the legacy in-process behavior for local configurations that opt out of DB.
    """

    def __init__(
        self,
        ttl_seconds: int = 1800,
        max_active: int = 4,
        max_completed: int = 100,
        clock=time.monotonic,
        session_factory=None,
        lease_seconds: int = 90,
        max_attempts: int = 3,
        cleanup_interval_seconds: int = 300,
    ):
        self._ttl = ttl_seconds
        self._max_active = max_active
        self._max_completed = max(0, max_completed)
        self._clock = clock
        self._session_factory = session_factory
        self._lease_seconds = max(30, lease_seconds)
        self._max_attempts = max(1, max_attempts)
        self._cleanup_interval_seconds = max(30, cleanup_interval_seconds)
        self._last_cleanup_at = 0.0
        self._persistence_maintenance = PersistenceMaintenance()
        self._handlers: dict[str, Callable] = {}
        self._jobs: dict[str, QueryJob] = {}
        self._active_cancels: dict[str, JobCancelToken] = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._workers: list[threading.Thread] = []
        self._worker_started = False

    def _open_session(self):
        session_factory = self._session_factory
        if session_factory is None:
            raise RuntimeError("Job persistence requires a configured session_factory.")
        return session_factory()

    def register_handler(self, job_type: str, handler: Callable) -> None:
        self._handlers[job_type] = handler
        if (
            self._session_factory is not None
            and not self._worker_started
            and not self._stop.is_set()
        ):
            self._worker_started = True
            for index in range(self._max_active):
                worker = threading.Thread(
                    target=self._worker_loop,
                    name=f"async-jobs-{index + 1}",
                    daemon=True,
                )
                self._workers.append(worker)
                worker.start()
        self._wake.set()

    def close(self, timeout: float = 2.0) -> None:
        """Stop background durable-job worker threads cleanly."""
        self._stop.set()
        self._wake.set()
        deadline = time.monotonic() + max(0.0, timeout)
        for worker in list(self._workers):
            if worker is threading.current_thread():
                continue
            remaining = max(0.0, deadline - time.monotonic())
            worker.join(timeout=remaining)

    def start(
        self,
        work: Callable[[str, Callable[[dict], None]], dict] | None = None,
        job_id=None,
        fingerprint="",
        *,
        job_type: str | None = None,
        payload: dict | None = None,
        exclusive: bool = False,
    ) -> str:
        job_id = str(job_id or uuid.uuid4())
        if self._session_factory is not None and job_type and payload is not None:
            job_id = self._persist_start(
                job_id, job_type, fingerprint, payload, exclusive=exclusive
            )
            self._wake.set()
            return job_id
        if work is None:
            raise ValueError(
                "A work handler is required when job persistence is disabled"
            )
        self._start_local(work, job_id, fingerprint)
        return job_id

    def _persist_start(
        self, job_id, job_type, fingerprint, payload, *, exclusive=False
    ):
        session = self._open_session()
        try:
            with session.begin():
                session.execute(select(func.pg_advisory_xact_lock(33954002)))
                existing = session.get(AsyncJobRecord, uuid.UUID(job_id))
                if existing:
                    if (
                        existing.fingerprint != fingerprint
                        or existing.job_type != job_type
                    ):
                        raise JobConflictError(
                            "This request ID belongs to a different job."
                        )
                    return job_id
                now = datetime.now(timezone.utc)
                if exclusive:
                    active = session.execute(
                        select(AsyncJobRecord.job_id)
                        .where(
                            AsyncJobRecord.job_type == job_type,
                            or_(
                                AsyncJobRecord.status == "queued",
                                (AsyncJobRecord.status == "running")
                                & (AsyncJobRecord.lease_expires_at > now),
                            ),
                        )
                        .order_by(AsyncJobRecord.created_at)
                        .limit(1)
                    ).scalar_one_or_none()
                    if active is not None:
                        return str(active)
                active = (
                    session.scalar(
                        select(func.count())
                        .select_from(AsyncJobRecord)
                        .where(
                            or_(
                                AsyncJobRecord.status == "queued",
                                (AsyncJobRecord.status == "running")
                                & (AsyncJobRecord.lease_expires_at > now),
                            )
                        )
                    )
                    or 0
                )
                if active >= self._max_active:
                    raise JobCapacityError(
                        "All investigation slots are busy. Wait for one to finish."
                    )
                session.add(
                    AsyncJobRecord(
                        job_id=uuid.UUID(job_id),
                        job_type=job_type,
                        fingerprint=fingerprint,
                        status="queued",
                        payload=payload,
                        events=[],
                        sequence=0,
                        attempts=0,
                        updated_at=now,
                    )
                )
                return job_id
        except IntegrityError:
            session.rollback()
            existing = session.get(AsyncJobRecord, uuid.UUID(job_id))
            if (
                not existing
                or existing.fingerprint != fingerprint
                or existing.job_type != job_type
            ):
                raise JobConflictError("This request ID belongs to a different job.")
            return job_id
        finally:
            session.close()

    @staticmethod
    def _control_action(row) -> str | None:
        return row.control_action

    @staticmethod
    def _set_control_action(row, action: str | None) -> None:
        row.control_action = action

    def _start_local(self, work, job_id, fingerprint):
        with self._lock:
            self._prune_local()
            if job_id in self._jobs:
                if self._jobs[job_id].fingerprint != fingerprint:
                    raise JobConflictError(
                        "This request ID belongs to a different investigation."
                    )
                return
            if (
                sum(job.status == "running" for job in self._jobs.values())
                >= self._max_active
            ):
                raise JobCapacityError(
                    "All investigation slots are busy. Wait for one to finish."
                )
            self._jobs[job_id] = QueryJob(fingerprint=fingerprint)
        try:
            threading.Thread(
                target=self._run_local,
                args=(job_id, work),
                name=f"query-{job_id[:8]}",
                daemon=True,
            ).start()
        except Exception:
            with self._lock:
                self._jobs.pop(job_id, None)
            raise

    def _prune_local(self):
        completed = sorted(
            (
                (job.finished_at, key)
                for key, job in self._jobs.items()
                if job.finished_at is not None
            ),
            key=lambda item: item[0],
        )
        for index, (finished, key) in enumerate(completed):
            if (
                self._clock() - finished >= self._ttl
                or index < len(completed) - self._max_completed
            ):
                del self._jobs[key]

    def _worker_loop(self):
        retry_delay = 1
        while not self._stop.is_set():
            try:
                claimed = self._claim_one()
                if claimed:
                    retry_delay = 1
                    self._run_durable(*claimed)
                    continue
            except Exception:
                if self._stop.is_set():
                    break
                logger.exception("[async_jobs] worker iteration failed")
                self._wake.wait(timeout=retry_delay)
                self._wake.clear()
                retry_delay = min(retry_delay * 2, 30)
                continue
            retry_delay = 1
            self._wake.wait(timeout=1)
            self._wake.clear()

    def _claim_one(self):
        if not self._handlers:
            return None
        now = datetime.now(timezone.utc)
        owner = str(uuid.uuid4())
        session = self._open_session()
        try:
            with session.begin():
                session.execute(select(func.pg_advisory_xact_lock(33954002)))
                monotonic_now = self._clock()
                if (
                    monotonic_now - self._last_cleanup_at
                    >= self._cleanup_interval_seconds
                ):
                    expired_before = now - timedelta(seconds=self._ttl)
                    # Abandoned queued work is no longer active after the TTL.
                    # Give it a terminal timestamp so normal retention applies.
                    session.execute(
                        update(AsyncJobRecord)
                        .where(
                            AsyncJobRecord.status == "queued",
                            AsyncJobRecord.created_at < expired_before,
                        )
                        .values(
                            status="error",
                            error="Queued investigation expired before a worker could start it.",
                            finished_at=now,
                            updated_at=now,
                        )
                    )
                    session.execute(
                        delete(AsyncJobRecord).where(
                            AsyncJobRecord.finished_at.is_not(None),
                            AsyncJobRecord.finished_at < expired_before,
                        )
                    )
                    self._persistence_maintenance.run_if_due(session)
                    self._last_cleanup_at = monotonic_now
                session.execute(
                    update(AsyncJobRecord)
                    .where(
                        AsyncJobRecord.job_type.in_(tuple(self._handlers)),
                        AsyncJobRecord.status == "running",
                        AsyncJobRecord.lease_expires_at <= now,
                        AsyncJobRecord.attempts >= self._max_attempts,
                    )
                    .values(
                        status="error",
                        error=(
                            "Investigation stopped after repeated pod interruptions. "
                            "Submit it again to retry."
                        ),
                        payload={},
                        result=None,
                        control_action=None,
                        lease_owner=None,
                        lease_expires_at=None,
                        finished_at=now,
                        updated_at=now,
                    )
                )
                active = (
                    session.scalar(
                        select(func.count())
                        .select_from(AsyncJobRecord)
                        .where(
                            AsyncJobRecord.status == "running",
                            AsyncJobRecord.lease_expires_at > now,
                        )
                    )
                    or 0
                )
                if not isinstance(active, int) or active >= self._max_active:
                    return None
                row = session.execute(
                    select(AsyncJobRecord)
                    .where(
                        AsyncJobRecord.job_type.in_(tuple(self._handlers)),
                        or_(
                            (AsyncJobRecord.status == "queued")
                            & AsyncJobRecord.control_action.is_(None),
                            (AsyncJobRecord.status == "running")
                            & (AsyncJobRecord.lease_expires_at <= now),
                        ),
                    )
                    .order_by(AsyncJobRecord.created_at)
                    .with_for_update(skip_locked=True)
                    .limit(1)
                ).scalar_one_or_none()
                if row is None:
                    return None
                row.status = "running"
                row.attempts += 1
                row.lease_owner = owner
                row.lease_expires_at = now + timedelta(seconds=self._lease_seconds)
                row.updated_at = now
                claimed = (
                    str(row.job_id),
                    row.job_type,
                    row.payload,
                    owner,
                    row.attempts,
                )
            return claimed
        finally:
            session.close()

    def _run_durable(self, job_id, job_type, payload, owner, attempt):  # noqa: C901
        handler = self._handlers[job_type]
        cancel_token = JobCancelToken()
        with self._lock:
            self._active_cancels[job_id] = cancel_token
        heartbeat_stop = threading.Event()

        def heartbeat():
            lease_interval = max(5, self._lease_seconds // 3)
            poll_interval = 1.0
            last_renewed = time.monotonic()
            while not heartbeat_stop.wait(poll_interval):
                if cancel_token.is_cancelled():
                    break
                # Fast cross-pod abort check (one PK lookup/sec per active job).
                poll_session = self._open_session()
                try:
                    state_row = poll_session.execute(
                        select(
                            AsyncJobRecord.control_action,
                            AsyncJobRecord.status,
                            AsyncJobRecord.lease_owner,
                        ).where(AsyncJobRecord.job_id == uuid.UUID(job_id))
                    ).first()
                    if state_row is not None and (
                        (
                            state_row[0] == "abort_requested"
                            and state_row[2] == owner
                        )
                        or state_row[1] == "cancelled"
                    ):
                        cancel_token.cancel()
                        break
                except Exception:
                    logger.debug(
                        "[async_jobs] abort poll failed job_id=%s",
                        job_id,
                        exc_info=True,
                    )
                finally:
                    poll_session.close()
                if time.monotonic() - last_renewed < lease_interval:
                    continue
                session = self._open_session()
                try:
                    session.query(AsyncJobRecord).filter_by(
                        job_id=uuid.UUID(job_id), status="running", lease_owner=owner
                    ).update(
                        {
                            AsyncJobRecord.lease_expires_at: datetime.now(timezone.utc)
                            + timedelta(seconds=self._lease_seconds),
                            AsyncJobRecord.updated_at: datetime.now(timezone.utc),
                        },
                        synchronize_session=False,
                    )
                    session.commit()
                    last_renewed = time.monotonic()
                except Exception:
                    session.rollback()
                    logger.exception(
                        "[async_jobs] failed to renew lease job_id=%s", job_id
                    )
                finally:
                    session.close()

        heartbeat_thread = threading.Thread(
            target=heartbeat, name=f"job-lease-{job_id[:8]}", daemon=True
        )
        heartbeat_thread.start()

        def publish(event):
            if event.get("type") not in {"checkpoint", "progress"}:
                return
            if cancel_token.is_cancelled():
                raise JobAborted("Aborted by user.")
            try:
                self._checkpoint(
                    job_id,
                    owner,
                    event=event if event.get("type") == "progress" else None,
                    finalizing=event.get("stage") == "finalizing",
                )
            except JobAborted:
                cancel_token.cancel()
                raise

        try:
            with bind_cancel_token(cancel_token):
                result = handler(payload, job_id, publish)
            if cancel_token.is_cancelled():
                self._finish(
                    job_id,
                    owner,
                    status="cancelled",
                    error="Aborted by user.",
                    force_cancelled=True,
                )
                return
            if result is not None:
                result = json.loads(json.dumps(result, ensure_ascii=False, default=str))
            self._finish(job_id, owner, status="complete", result=result)
        except (JobAborted, JobAbortedError):
            cancel_token.cancel()
            self._finish(
                job_id,
                owner,
                status="cancelled",
                error="Aborted by user.",
                force_cancelled=True,
            )
        except Exception:
            if cancel_token.is_cancelled():
                self._finish(
                    job_id,
                    owner,
                    status="cancelled",
                    error="Aborted by user.",
                    force_cancelled=True,
                )
                return
            logger.exception(
                "[async_jobs] job failed job_id=%s type=%s attempt=%s",
                job_id,
                job_type,
                attempt,
            )
            self._finish(
                job_id,
                owner,
                status="error",
                error="Investigation failed. Check the service logs for this query ID.",
            )
        finally:
            heartbeat_stop.set()
            with self._lock:
                if self._active_cancels.get(job_id) is cancel_token:
                    self._active_cancels.pop(job_id, None)

    def _finish(self, job_id, owner, *, status, result=None, error=None, force_cancelled=False):
        now = datetime.now(timezone.utc)
        session = self._open_session()
        try:
            with session.begin():
                row = session.execute(
                    select(AsyncJobRecord)
                    .where(
                        AsyncJobRecord.job_id == uuid.UUID(job_id),
                        AsyncJobRecord.status == "running",
                        AsyncJobRecord.lease_owner == owner,
                    )
                    .with_for_update()
                ).scalar_one_or_none()
                if row is None:
                    return
                if force_cancelled or self._control_action(row) == "abort_requested":
                    status, result, error = "cancelled", None, "Aborted by user."
                row.status = status
                row.result = result
                row.error = error
                row.control_action = None
                if status in {"complete", "error", "cancelled"}:
                    # The job no longer needs its input payload. In particular,
                    # uploaded file bytes should not remain in Postgres until TTL.
                    row.payload = {}
                row.lease_owner = None
                row.lease_expires_at = None
                row.updated_at = now
                row.finished_at = (
                    now if status in {"complete", "error", "cancelled"} else None
                )
        except Exception:
            session.rollback()
            logger.exception("[async_jobs] failed to save job result job_id=%s", job_id)
        finally:
            session.close()
        self._wake.set()

    def _run_local(self, job_id, work):
        def publish(event):
            if event.get("type") != "progress":
                return
            with self._lock:
                job = self._jobs[job_id]
                job.sequence += 1
                progress_event = {
                    "sequence": job.sequence,
                    "type": "progress",
                    "stage": str(event.get("stage", ""))[:100],
                    "message": str(event.get("message", ""))[:2000],
                }
                for key in ("current", "total"):
                    if isinstance(event.get(key), int) and event[key] >= 0:
                        progress_event[key] = event[key]
                job.events.append(progress_event)

        try:
            result = work(job_id, publish)
            with self._lock:
                self._jobs[job_id].result = result
                self._jobs[job_id].status = "complete"
        except (JobAborted, JobAbortedError):
            with self._lock:
                self._jobs[job_id].error = "Aborted by user."
                self._jobs[job_id].status = "cancelled"
        except Exception:
            with self._lock:
                self._jobs[
                    job_id
                ].error = (
                    "Investigation failed. Check the service logs for this query ID."
                )
                self._jobs[job_id].status = "error"
        finally:
            with self._lock:
                self._jobs[job_id].finished_at = self._clock()
                self._prune_local()

    def snapshot(self, job_id: str, after: int = 0) -> dict | None:
        if self._session_factory is not None:
            session = self._open_session()
            try:
                row = session.get(AsyncJobRecord, uuid.UUID(job_id))
                if row is None:
                    return None
                control_action = self._control_action(row)
                return {
                    "query_id": job_id,
                    "status": row.status,
                    "control_action": control_action,
                    "events": [
                        event
                        for event in (row.events or [])
                        if event["sequence"] > after
                    ],
                    "next_cursor": row.sequence,
                    "result": row.result,
                    "error": row.error,
                }
            finally:
                session.close()
        with self._lock:
            self._prune_local()
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {
                "query_id": job_id,
                "status": job.status,
                "control_action": job.control_action,
                "events": [event for event in job.events if event["sequence"] > after],
                "next_cursor": job.sequence,
                "result": job.result,
                "error": job.error,
            }

    @staticmethod
    def _mark_paused(row) -> None:
        QueryJobs._set_control_action(row, "paused")
        events = list(row.events or [])
        row.sequence += 1
        events.append(
            {
                "sequence": row.sequence,
                "type": "progress",
                "stage": "paused",
                "message": "Paused safely between investigation steps.",
            }
        )
        row.events = events[-256:]
        row.updated_at = datetime.now(timezone.utc)

    def _append_progress(self, row, event) -> None:
        events = list(row.events or [])
        row.sequence += 1
        progress_event = {
            "sequence": row.sequence,
            "type": "progress",
            "stage": str(event.get("stage", ""))[:100],
            "message": str(event.get("message", ""))[:2000],
        }
        for key in ("current", "total"):
            if isinstance(event.get(key), int) and event[key] >= 0:
                progress_event[key] = event[key]
        events.append(progress_event)
        row.events = events[-256:]
        row.lease_expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=self._lease_seconds
        )
        row.updated_at = datetime.now(timezone.utc)

    def _checkpoint(
        self, job_id: str, owner: str, *, event=None, finalizing: bool = False
    ) -> None:
        """Persist progress and wait at safe boundaries while paused or aborting."""
        while True:
            session = self._open_session()
            try:
                with session.begin():
                    row = session.execute(
                        select(AsyncJobRecord)
                        .where(
                            AsyncJobRecord.job_id == uuid.UUID(job_id),
                            AsyncJobRecord.status == "running",
                            AsyncJobRecord.lease_owner == owner,
                        )
                        .with_for_update()
                    ).scalar_one_or_none()
                    if row is None:
                        raise JobAborted("Job lease ended before checkpoint.")
                    control_action = self._control_action(row)
                    if control_action == "abort_requested":
                        raise JobAborted("Aborted by user.")
                    if control_action == "pause_requested":
                        self._mark_paused(row)
                        control_action = "paused"
                    paused = control_action == "paused"
                    if finalizing and not paused:
                        self._set_control_action(row, "finalizing")
                    if event is not None and not paused:
                        self._append_progress(row, event)
            finally:
                session.close()
            if not paused:
                return
            time.sleep(0.5)

    @staticmethod
    def _validate_control(row, action: str) -> None:
        if row.status in {"complete", "error", "cancelled"}:
            raise JobConflictError("This investigation has already finished.")
        if QueryJobs._control_action(row) == "finalizing":
            raise JobConflictError(
                "This investigation is finishing and can no longer be controlled."
            )
        if QueryJobs._control_action(row) == "abort_requested" and action != "abort":
            raise JobConflictError("This investigation is already being aborted.")

    @staticmethod
    def _apply_control(row, action: str, now: datetime) -> None:
        if action == "pause":
            if QueryJobs._control_action(row) not in {"pause_requested", "paused"}:
                QueryJobs._set_control_action(row, "pause_requested")
        elif action == "resume":
            if QueryJobs._control_action(row) not in {"pause_requested", "paused"}:
                raise JobConflictError("This investigation is not paused.")
            QueryJobs._set_control_action(row, None)
        elif row.status == "queued":
            row.status = "cancelled"
            row.error = "Aborted by user."
            row.payload = {}
            row.finished_at = now
            row.lease_owner = None
            row.lease_expires_at = None
            QueryJobs._set_control_action(row, None)
        else:
            QueryJobs._set_control_action(row, "abort_requested")
        row.updated_at = now

    def control(self, job_id: str, action: str) -> dict:
        """Request a safe pause, resume, or abort for a durable job."""
        if action not in {"pause", "resume", "abort"}:
            raise ValueError("action must be pause, resume, or abort")
        session = self._open_session()
        try:
            with session.begin():
                row = session.execute(
                    select(AsyncJobRecord)
                    .where(AsyncJobRecord.job_id == uuid.UUID(job_id))
                    .with_for_update()
                ).scalar_one_or_none()
                if row is None:
                    raise LookupError("Investigation not found or expired.")
                if row.job_type != "playground_query":
                    raise ValueError(
                        "Only Playground investigations can be controlled here."
                    )
                self._validate_control(row, action)
                now = datetime.now(timezone.utc)
                self._apply_control(row, action, now)
                result = {
                    "query_id": job_id,
                    "status": row.status,
                    "control_action": self._control_action(row),
                }
            if action == "abort":
                with self._lock:
                    cancel_token = self._active_cancels.get(job_id)
                if cancel_token is not None:
                    cancel_token.cancel()
            self._wake.set()
            return result
        finally:
            session.close()
