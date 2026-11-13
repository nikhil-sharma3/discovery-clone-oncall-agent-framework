"""Bounded on-demand warming owned by the internal cache sync service."""

import queue
import re
import shutil
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from src.integrations.repository_cache import RepositoryCacheError
from src.services.metrics import repository_refresh


def cache_bytes(root):
    size = 0
    for path in root.rglob("*"):
        if path.is_symlink():
            continue
        try:
            if path.is_file():
                size += path.stat().st_size
        except FileNotFoundError:
            continue  # Concurrent atomic Git rename.
    return size


@dataclass
class WarmJob:
    event: threading.Event = field(default_factory=threading.Event)
    reason: str = "queued"
    finished: float | None = None


class RepositoryRevisionWarmer:
    """One warming thread, bounded queue, admission limits and failure cooldown."""

    def __init__(self, writer, *, max_commits=16, max_per_query=3, max_bytes=3 * 1024**3, wait_seconds=5):
        self.writer = writer
        self.max_commits, self.max_per_query, self.max_bytes = max_commits, max_per_query, max_bytes
        self.wait_seconds = wait_seconds
        self._queue = queue.Queue(maxsize=8)
        self._jobs = OrderedDict()
        self._lock = threading.Lock()
        self._thread = None

    def ensure(self, repo, sha, state):
        if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
            raise RepositoryCacheError(
                "Historical warming requires an exact 40-character commit SHA; branches/tags are not guessed"
            )
        self.writer._repo(repo)  # Registry and symlink checks before queueing.
        sha = sha.lower()
        key = (repo, sha)
        with self._lock:
            if self.writer._stop.is_set():
                raise RepositoryCacheError("Cache sync service is stopping")
            attempts = state.setdefault("_repository_warm_requests", set())
            if key not in attempts and len(attempts) >= self.max_per_query:
                raise RepositoryCacheError(
                    "This investigation reached its historical warming limit; use PAT readers for known paths"
                )
            attempts.add(key)
            job = self._jobs.get(key)
            if job and job.finished and time.monotonic() - job.finished >= 300:
                self._jobs.pop(key)
                job = None
            if job is None:
                job = self._enqueue(repo, sha, key)
        if not job.event.wait(self.wait_seconds):
            raise RepositoryCacheError(
                "Historical warming is pending in the sync worker; continue independent work or use PAT exact-file reads. "
                "Do not repeatedly poll"
            )
        if job.reason != "ready":
            raise RepositoryCacheError("Historical warming unavailable: " + job.reason)

    def _enqueue(self, repo, sha, key):
        # Caller holds the admission lock; completed jobs alone can be forgotten.
        if len(self._jobs) >= 64:
            for old_key, old_job in list(self._jobs.items()):
                if old_job.finished:
                    self._jobs.pop(old_key)
                    break
        job = WarmJob()
        try:
            self._queue.put_nowait((repo, sha, job))
        except queue.Full:
            raise RepositoryCacheError("Historical warming queue is full; use PAT readers without waiting") from None
        self._jobs[key] = job
        if self._thread is None:
            self._thread = threading.Thread(target=self._work, name="repository-cache-warm", daemon=True)
            self._thread.start()
        return job

    def _work(self):
        while not self.writer._stop.is_set():
            try:
                repo, sha, job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                with repository_refresh("fetch"):
                    self.warm(repo, sha)
                job.reason = "ready"
            except Exception as error:
                from src.integrations.repository_diagnostics import (
                    repository_diagnostic,
                )

                job.reason = repository_diagnostic(str(error), self.writer._token)
            finally:
                with self._lock:
                    job.finished = time.monotonic()
                    job.event.set()
                self._queue.task_done()

    def warm(self, repo, sha):
        if self.writer.read_only:
            raise RepositoryCacheError("Only the cache sync writer may warm revisions")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise RepositoryCacheError("Warming requires an exact lowercase SHA")
        with self.writer._locked(repo):
            try:
                return self.writer._commit(repo, sha)
            except RepositoryCacheError:
                pass
            if sum(1 for _ in self.writer.root.glob("*.git/refs/cache/commits/*")) >= self.max_commits:
                raise RepositoryCacheError("Retained historical commit cap reached; no active objects are evicted")
            if cache_bytes(self.writer.root) >= self.max_bytes or shutil.disk_usage(self.writer.root).free < 256 * 1024**2:
                raise RepositoryCacheError("Cache warming disk admission budget reached")
            self.writer._initialize(repo)
            self.writer._run(
                repo,
                "fetch",
                "--atomic",
                "--no-write-fetch-head",
                "--no-tags",
                "--no-prune",
                "--depth=1",
                self.writer._url(repo),
                f"{sha}:refs/cache/commits/{sha}",
                network=True,
                budget_bytes=self.max_bytes,
            )
            if self.writer._commit(repo, f"refs/cache/commits/{sha}") != sha:
                raise RepositoryCacheError("Warmed revision did not match the requested SHA")
            return sha
