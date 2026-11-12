"""Bounded, process-local investigations for short HTTP polling requests."""

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Callable


class JobCapacityError(Exception):
    pass


class JobConflictError(Exception):
    pass


@dataclass
class QueryJob:
    fingerprint: str = ""
    status: str = "running"
    events: deque = field(default_factory=lambda: deque(maxlen=256))
    sequence: int = 0
    result: dict | None = None
    error: str | None = None
    finished_at: float | None = None


class QueryJobs:
    def __init__(self, ttl_seconds: int = 1800, max_active: int = 4, max_completed: int = 20, clock=time.monotonic):
        self._ttl = ttl_seconds
        self._max_active = max_active
        self._max_completed = max_completed
        self._clock = clock
        self._jobs: dict[str, QueryJob] = {}
        self._lock = threading.Lock()

    def _prune(self):
        completed = sorted(
            ((job.finished_at, key) for key, job in self._jobs.items() if job.finished_at is not None),
            key=lambda item: item[0],
        )
        for index, (finished, key) in enumerate(completed):
            if self._clock() - finished >= self._ttl or index < len(completed) - self._max_completed:
                del self._jobs[key]

    def start(self, work: Callable[[str, Callable[[dict], None]], dict], job_id=None, fingerprint="") -> str:
        with self._lock:
            self._prune()
            job_id = job_id or str(uuid.uuid4())
            if job_id in self._jobs:
                if self._jobs[job_id].fingerprint != fingerprint:
                    raise JobConflictError("This request ID belongs to a different investigation.")
                return job_id
            if sum(job.status == "running" for job in self._jobs.values()) >= self._max_active:
                raise JobCapacityError("All investigation slots are busy. Wait for a running investigation to finish.")
            self._jobs[job_id] = QueryJob(fingerprint=fingerprint)
        try:
            threading.Thread(target=self._run, args=(job_id, work), name=f"query-{job_id[:8]}", daemon=True).start()
        except Exception:
            with self._lock:
                del self._jobs[job_id]
            raise
        return job_id

    def _run(self, job_id, work):
        def publish(event):
            # Progress only: final results are stored once, outside the event ring.
            if event.get("type") != "progress":
                return
            with self._lock:
                job = self._jobs[job_id]
                job.sequence += 1
                job.events.append(
                    {
                        "sequence": job.sequence,
                        "type": "progress",
                        "stage": str(event.get("stage", ""))[:100],
                        "message": str(event.get("message", ""))[:2000],
                    }
                )

        try:
            result = work(job_id, publish)
            with self._lock:
                self._jobs[job_id].result = result
                self._jobs[job_id].status = "complete"
        except Exception:
            # The caller logs the failure; keep exception details out of the API.
            with self._lock:
                self._jobs[job_id].error = "Investigation failed. Check the service logs for this query ID."
                self._jobs[job_id].status = "error"
        finally:
            with self._lock:
                self._jobs[job_id].finished_at = self._clock()
                self._prune()

    def snapshot(self, job_id: str, after: int = 0) -> dict | None:
        with self._lock:
            self._prune()
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {
                "query_id": job_id,
                "status": job.status,
                "events": [event for event in job.events if event["sequence"] > after],
                "next_cursor": job.sequence,
                "result": job.result,
                "error": job.error,
            }
