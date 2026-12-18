"""Disposable Git objects shared by agents in one investigation."""

import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from copy import copy
from datetime import datetime, timezone
from pathlib import Path

from src.integrations.repository_cache import (
    APPROVED_REPOSITORIES,
    RepositoryCache,
    RepositoryCacheError,
)
from src.llm.progress import JobAbortedError, get_cancel_token, raise_if_cancelled

logger = logging.getLogger(__name__)


@contextmanager
def _directory_lock(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _pin_shared_reader(cache, repo, state):
    if not isinstance(cache, RepositoryCache) or not cache.read_only:
        return cache
    with state.setdefault("_repository_reader_lock", threading.Lock()):
        if "_repository_reader" not in state:
            reader = copy(cache)
            reader.fixed_paths = {}
            state["_repository_reader"] = reader
            state["_repository_leases"] = ExitStack()
        reader = state["_repository_reader"]
        if repo not in reader.fixed_paths and repo in APPROVED_REPOSITORIES:
            if path := cache.lease_path(repo, state["_repository_leases"]):
                reader.fixed_paths[repo] = path
        return reader


def snapshot_reader(cache, state, repo, *commits):
    session = state.get("_repository_session")
    if session and any((repo, commit) in session.commits for commit in commits):
        return session.reader
    return state.get("_repository_reader", cache)


def resolve_snapshot(cache, sessions, repo, ref, state, github_reader=None):
    """Pin each requested ref once, across all tools sharing this request."""
    if cache is None:
        return ref
    key = repo, ref
    lock = state.setdefault("_repository_revision_locks", {}).setdefault(
        key, threading.Lock()
    )
    with lock:
        revisions = state.setdefault("_repository_revisions", {})
        if key in revisions:
            return revisions[key]
        try:
            shared = _pin_shared_reader(cache, repo, state)
            commit = shared.resolve(repo, ref)
            if (
                ref == "HEAD"
                and isinstance(shared, RepositoryCache)
                and shared.read_only
            ):
                _record_refresh_age(shared, repo, state)
        except RepositoryCacheError:
            if sessions is None:
                raise
            raise_if_cancelled(state)
            session = sessions.get(state)
            session.attach_cancel_token(get_cancel_token(state))
            if "_repository_reader" in state:
                session.reader.alternate_cache = state["_repository_reader"]
            fetch_ref = ref
            if re.fullmatch(r"[0-9a-fA-F]{7,39}", ref):
                fetch_ref = _resolve_prefix(session, repo, ref, github_reader)
            commit = session.fetch(repo, fetch_ref)
        revisions[key] = commit
        return commit


def _record_refresh_age(cache, repo, state):
    try:
        updated = (cache._repo(repo) / "cache-refreshed").stat().st_mtime
    except OSError:
        note = "The cached default branch has no verified refresh timestamp."
    else:
        if time.time() - updated <= cache.refresh_seconds:
            return
        observed = datetime.fromtimestamp(updated, timezone.utc).isoformat(
            timespec="seconds"
        )
        note = f"Last successful cache refresh was {observed}; the remote default branch may have advanced."
    state.setdefault("_repository_freshness", {})[repo] = note


def _resolve_prefix(session, repo, ref, github_reader):
    try:
        sha = session.reader.resolve(repo, ref)
        if isinstance(sha, str) and sha.startswith(ref.lower()):
            return sha
    except RepositoryCacheError:
        pass
    if github_reader is not None:
        try:
            raw, _ = github_reader.read_resource(repo, "commit", ref=ref)
            sha = json.loads(raw)["sha"]
        except (ValueError, KeyError, TypeError, OSError) as error:
            raise RepositoryCacheError(
                "Could not resolve abbreviated commit; use its full SHA."
            ) from error
        if (
            isinstance(sha, str)
            and re.fullmatch("[0-9a-f]{40}", sha)
            and sha.startswith(ref.lower())
        ):
            return sha
    raise RepositoryCacheError(
        "Could not resolve abbreviated commit; use its full SHA."
    )


def close_repository_session(state):
    session = state.pop("_repository_session", None)
    try:
        if session:
            session.close()
    finally:
        state.pop("_repository_reader", None)
        if leases := state.pop("_repository_leases", None):
            leases.close()


class RepositorySessions:
    def __init__(self, writer, max_bytes, max_refs):
        if writer.read_only:
            raise RepositoryCacheError("Session fetch requires a cache sync writer")
        self.writer = writer
        self.root = writer.root / ".sessions"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.max_bytes = max_bytes
        self.max_refs = max_refs
        self.lock = threading.Lock()
        threading.Thread(
            target=self._sweep, name="repository-session-cleanup", daemon=True
        ).start()

    def _sweep(self):
        while not self.writer._stop.is_set():
            try:
                self.cleanup()
            except OSError:
                logger.exception("Could not clean abandoned repository sessions")
            self.writer._stop.wait(300)

    def cleanup(self):
        # Creation and acquisition of the lifetime lease must appear atomic to
        # cleaners, including cleaners running in another server process.
        with _directory_lock(self.root):
            for path in self.root.glob("session-*"):
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                except FileNotFoundError:
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    shutil.rmtree(path)
                except BlockingIOError:
                    continue
                finally:
                    os.close(fd)

    def get(self, state):
        with self.lock:
            if "_repository_session" not in state:
                with _directory_lock(self.root):
                    path = Path(tempfile.mkdtemp(prefix="session-", dir=self.root))
                    state["_repository_session"] = RepositorySession(self, path)
            return state["_repository_session"]


class RepositorySession:
    def __init__(self, manager, path):
        self.manager = manager
        self.lease = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        fcntl.flock(self.lease, fcntl.LOCK_EX)
        self.cache = RepositoryCache(
            str(path), manager.writer._token, read_only=False, temporary=True
        )
        self.cache.budget_root = manager.root
        self.reader = RepositoryCache(str(path), temporary=True)
        self.reader.alternate_cache = manager.writer
        self.lock = threading.Lock()
        self._cancel_lock = threading.Lock()
        self._cancel_unregisters = []
        self._attached_tokens = set()
        self.refs = {}
        self.failed_fetches = {}
        self.commits = set()

    def attach_cancel_token(self, token):
        if token is None:
            return
        with self._cancel_lock:
            if id(token) in self._attached_tokens:
                return
            self._attached_tokens.add(id(token))
            unregister = token.register_hook(self.cache._stop.set)
            self._cancel_unregisters.append(unregister)

    def close(self):
        # Signal any active fetch before acquiring self.lock so close() wakes it immediately.
        self.cache._stop.set()
        with self._cancel_lock:
            unregisters = list(self._cancel_unregisters)
            self._cancel_unregisters.clear()
            self._attached_tokens.clear()
        for unregister in unregisters:
            unregister()
        with self.lock, _directory_lock(self.manager.root):
            try:
                shutil.rmtree(self.cache.root)
            finally:
                os.close(self.lease)

    def fetch(self, repo, ref):
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}", ref) or ".." in ref:
            raise RepositoryCacheError(
                "Use HEAD, a commit SHA, or an exact branch/tag name."
            )
        if self.cache._stop.is_set():
            raise JobAbortedError("Aborted by user.")
        with self.lock:
            if self.cache._stop.is_set():
                raise JobAbortedError("Aborted by user.")
            key = repo, ref
            if key in self.refs:
                return self.refs[key]
            if (repo, ref.lower()) in self.commits:
                return ref.lower()
            failure = self.failed_fetches.get(key)
            if failure and time.monotonic() < failure[0]:
                raise RepositoryCacheError(failure[1])
            if len(self.refs) >= self.manager.max_refs:
                raise RepositoryCacheError(
                    "Investigation historical revision limit reached"
                )
            try:
                self.cache._initialize(repo)
                self.cache._run(
                    repo,
                    "fetch",
                    "--depth=1",
                    "--no-tags",
                    "--no-prune",
                    self.manager.writer._url(repo),
                    ref,
                    network=True,
                    budget_bytes=self.manager.max_bytes,
                )
                commit = self.cache._commit(repo, "FETCH_HEAD")
            except RepositoryCacheError as error:
                if self.cache._stop.is_set():
                    raise JobAbortedError("Aborted by user.") from error
                self.failed_fetches[key] = (time.monotonic() + 60, str(error))
                raise
            self.commits.add((repo, commit))
            self.refs[key] = commit
            return commit
