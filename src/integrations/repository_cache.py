"""Shared read-only Git objects; investigations pin commits, never switch checkouts."""

from __future__ import annotations

import fcntl
import fnmatch
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from copy import copy
from pathlib import Path

from src.integrations.repository_diagnostics import (
    repository_diagnostic as _git_diagnostic,
)
from src.integrations.repository_generations import RepositoryGenerations
from src.services.metrics import (
    repository_counts,
    repository_refresh,
    repository_last_refresh,
)
from src.settings import setting
from src.agents.team_context import BUNDLED_CONTEXT_DIR, REPOSITORIES, TEAM_CONTEXT_DIR
from src.agents.team_config import all_team_repositories

logger = logging.getLogger(__name__)

# The shared cache may contain every configured team's repositories. Individual
# MCP calls still select the active team's scope at request time.
APPROVED_REPOSITORIES = tuple(
    dict.fromkeys(
        (
            *REPOSITORIES["refresh"],
            *(all_team_repositories() if TEAM_CONTEXT_DIR == BUNDLED_CONTEXT_DIR else ()),
        )
    )
)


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


def is_hotstar_repo_slug(repo: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", repo))


class RepositoryCacheError(ValueError):
    pass


class RepositoryIntegrityError(RepositoryCacheError):
    """The local repository needs replacement; the remote may still be healthy."""


def _git_failure(operation, code, stderr, repo, path):
    reason = stderr.decode("utf-8", errors="replace").lower()
    for token, category in (
        ("authentication failed", "authentication failed"),
        ("returned error: 403", "access denied"),
        ("repository not found", "repository unavailable"),
        ("certificate", "TLS verification failed"),
        ("no space left", "insufficient disk space"),
        ("permission denied", "permission denied"),
        ("could not resolve host", "DNS lookup failed"),
    ):
        if token in reason:
            return RepositoryCacheError(
                f"Git {operation} for hotstar/{repo}: {category}."
            )
    local_object_missing = re.search(r"could not read [0-9a-f]{40}\b", reason)
    local_damage = (
        "could not parse commit",
        "bad object",
        "object file is empty",
        "is corrupt",
        "invalid sha1 pointer",
        "not a git repository",
        "missing blob",
        "missing tree",
        "missing commit",
        "invalid shallow",
    )
    if operation == "fsck" or (
        operation != "ls-remote"
        and (local_object_missing or any(message in reason for message in local_damage))
    ):
        return RepositoryIntegrityError(
            f"Local Git object database is inconsistent for {repo}."
        )
    # A recent ref lock can belong to Git; retry it normally. Never unlink Git's lock.
    if ".lock" in reason and "file exists" in reason:
        for lock in path.rglob("*.lock"):
            if str(lock).lower() in reason and time.time() - lock.stat().st_mtime > 300:
                return RepositoryIntegrityError(f"Local Git lock persists for {repo}.")
    return RepositoryCacheError(
        f"Git {operation} failed for hotstar/{repo} (exit {code}). Check repository diagnostics."
    )


class RepositoryFileNotFound(RepositoryCacheError):
    pass


class RepositoryCache:
    def __init__(
        self,
        root: str,
        token: str = "",
        refresh_seconds: int = 300,
        *,
        read_only: bool = True,
        temporary=False,
    ):
        self.root = Path(root).expanduser().resolve()
        self.read_only = read_only
        self.temporary = temporary
        if not read_only:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.budget_root = self.root
        self.alternate_cache = None
        self.fixed_paths = {}
        self._token = token
        self.refresh_seconds = refresh_seconds
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None

    def _repo(self, repo: str) -> Path:
        if not is_hotstar_repo_slug(repo) or (
            not self.temporary and repo not in APPROVED_REPOSITORIES
        ):
            raise RepositoryCacheError(
                "Repository is outside the approved Hotstar cache registry."
            )
        path = self.fixed_paths.get(repo)
        if path is None:
            path = RepositoryGenerations(self.root, repo).active()
        if path.is_symlink():
            raise RepositoryCacheError("Repository cache must not be a symbolic link.")
        return path

    def lease_path(self, repo, stack):
        self._repo(repo)  # Validate before using the slug in any path.
        return stack.enter_context(RepositoryGenerations(self.root, repo).lease())

    @contextmanager
    def _locked(self, repo: str):
        if self.read_only:
            raise RepositoryCacheError(
                "Investigation cache is strictly read-only; only the internal refresh worker can update it."
            )
        # flock coordinates workers across processes as well as concurrent agents.
        self._repo(repo)
        with (self.root / (repo + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _run(  # noqa: C901 - coordinates repository cache loading and fallback
        self,
        repo: str,
        *args: str,
        network: bool = False,
        allowed_codes=(0,),
        budget_bytes=None,
    ) -> bytes:  # noqa: C901
        # No investigation can checkout/reset/stash/merge or move refs directly.
        # After initial bare creation, fetch is the only Git mutation permitted.
        if not args or args[0] not in {
            "init",
            "fetch",
            "ls-remote",
            "rev-parse",
            "cat-file",
            "show",
            "ls-tree",
            "grep",
            "diff",
            "fsck",
        }:
            raise RepositoryCacheError(
                "Only fetch and read-only Git commands are permitted in the shared cache."
            )
        if self.read_only and (
            network or args[0] in {"init", "fetch", "ls-remote", "fsck"}
        ):
            raise RepositoryCacheError(
                "Investigation cache is strictly read-only; network fetches belong to the internal refresh worker."
            )
        path = self._repo(repo)
        if args[0] == "init" and (path / "HEAD").exists():
            raise RepositoryCacheError(
                "An existing shared repository cannot be reinitialized."
            )
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.pop("GITHUB_PAT", None)
        env.update(
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CONFIG_NOSYSTEM="1",
        )
        if (
            self.alternate_cache is not None
            and repo in APPROVED_REPOSITORIES
            and not network
            and args[0] not in {"init", "fetch", "ls-remote", "fsck"}
        ):
            objects = self.alternate_cache._repo(repo) / "objects"
            if objects.is_dir():
                env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects)
        if self.read_only:
            env["GIT_OPTIONAL_LOCKS"] = "0"
        ca = setting("REQUESTS_CA_BUNDLE")
        if ca:
            env["GIT_SSL_CAINFO"] = ca
        command = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "credential.helper=",
            "-c",
            "gc.auto=0",
            "-c",
            "fetch.fsckObjects=true",
            "-c",
            "maintenance.auto=false",
            "-c",
            "protocol.file.allow=never",
            *([] if args[0] == "ls-remote" else ["--git-dir=" + str(path)]),
            *args,
        ]
        # The askpass program contains no credentials; PAT exists only in the
        # network subprocess environment, never URL, argv, logs or Git config.
        with tempfile.TemporaryDirectory(prefix="repository-auth-") as temp:
            if network:
                helper = Path(temp) / "askpass"
                helper.write_text(
                    (
                        '#!/bin/sh\ncase "$1" in *Username*) printf '
                        '"%s\\n" x-access-token ;; *) printf "%s\\n" '
                        '"$GITHUB_PAT" ;; esac\n'
                    )
                )
                helper.chmod(0o700)
                env.update(GIT_ASKPASS=str(helper), GITHUB_PAT=self._token)
            try:
                # Spool output to disk so broad grep results cannot exhaust RAM.
                with tempfile.TemporaryFile() as output:
                    result = (
                        self._bounded_fetch(command, env, output, budget_bytes)
                        if args[0] == "fetch"
                        else self._bounded_command(
                            command,
                            env,
                            output,
                            timeout=30,
                        )
                        if (
                            self.temporary
                            and not network
                            and args[0] in {"grep", "diff"}
                        )
                        else subprocess.run(
                            command,
                            env=env,
                            stdout=output,
                            stderr=subprocess.PIPE,
                            timeout=180 if network or args[0] == "fsck" else 30,
                            check=False,
                        )
                    )
                    if result.returncode not in allowed_codes:
                        if logger.isEnabledFor(logging.DEBUG):
                            logger.debug(
                                "Repository Git failure repo=hotstar/%s operation=%s exit=%s stderr=%s",
                                repo,
                                args[0],
                                result.returncode,
                                _git_diagnostic(result.stderr or b"", self._token),
                            )
                        # Git stderr may contain credentials or response headers.
                        raise _git_failure(
                            args[0], result.returncode, result.stderr or b"", repo, path
                        )
                    output.seek(0)
                    data = output.read(2_000_001)
                    if len(data) > 2_000_000:
                        raise RepositoryCacheError(
                            "Repository result exceeds 2 MB; narrow the file or search path."
                        )
                    return data
            except (subprocess.TimeoutExpired, OSError) as error:
                logger.debug(
                    "Repository Git could not complete repo=hotstar/%s operation=%s reason=%s",
                    repo,
                    args[0],
                    type(error).__name__,
                )
                raise RepositoryCacheError(
                    f"Git {args[0]} could not complete for hotstar/{repo}."
                ) from error

    def _terminate_process_group(self, process, *, fast: bool = False):
        grace = 1.0 if fast else 5.0
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=grace)
        except ProcessLookupError:
            process.wait(timeout=grace)

    def _bounded_command(self, command, env, output, *, timeout: float):
        if self._stop.is_set():
            raise RepositoryCacheError("Repository command stopped")
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(
                command, env=env, stdout=output, stderr=errors, start_new_session=True
            )
            try:
                deadline = time.monotonic() + timeout
                while process.poll() is None:
                    if self._stop.is_set():
                        raise RepositoryCacheError("Repository command stopped")
                    if time.monotonic() >= deadline:
                        raise RepositoryCacheError(
                            "Repository command exceeded its deadline"
                        )
                    try:
                        process.wait(timeout=0.1)
                    except subprocess.TimeoutExpired:
                        pass
                errors.seek(0)
                return subprocess.CompletedProcess(
                    command, process.returncode, stderr=errors.read(8192)
                )
            finally:
                if process.poll() is None:
                    self._terminate_process_group(
                        process, fast=self._stop.is_set()
                    )

    def _bounded_fetch(self, command, env, output, budget_bytes):
        if self._stop.is_set():
            raise RepositoryCacheError(
                "Repository fetch stopped or exceeded its deadline"
            )
        if self._disk_limit_reached(budget_bytes):
            raise RepositoryCacheError("Repository fetch disk admission budget reached")

        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(
                command, env=env, stdout=output, stderr=errors, start_new_session=True
            )
            try:
                deadline = time.monotonic() + (60 if budget_bytes is not None else 180)
                next_disk_check = None
                while process.poll() is None:
                    now = time.monotonic()
                    if self._stop.is_set() or now >= deadline:
                        raise RepositoryCacheError(
                            "Repository fetch stopped or exceeded its deadline"
                        )
                    if next_disk_check is None or now >= next_disk_check:
                        if self._disk_limit_reached(budget_bytes):
                            raise RepositoryCacheError(
                                "Repository fetch crossed its monitored disk budget"
                            )
                        next_disk_check = now + 2.0
                    try:
                        process.wait(timeout=0.1)
                    except subprocess.TimeoutExpired:
                        pass
                errors.seek(0)
                return subprocess.CompletedProcess(
                    command, process.returncode, stderr=errors.read(8192)
                )
            finally:
                if process.poll() is None:
                    self._terminate_process_group(
                        process, fast=self._stop.is_set()
                    )

    def _disk_limit_reached(self, budget_bytes):
        return (
            budget_bytes is not None and cache_bytes(self.budget_root) >= budget_bytes
        ) or shutil.disk_usage(self.root).free < 256 * 1024**2

    def _url(self, repo: str) -> str:
        return f"https://github.com/hotstar/{repo}.git"

    def _initialize(self, repo: str):
        path = self._repo(repo)
        if not (path / "HEAD").exists():
            self._run(repo, "init", "--bare", str(path))

    def refresh(self, repo: str, *, force: bool = False) -> str:
        with self._locked(repo):
            generations = RepositoryGenerations(self.root, repo)
            try:
                generations.collect()
            except OSError as error:
                logger.warning(
                    "Could not clean retired repository cache for %s: %s", repo, error
                )
            marker = self._repo(repo) / "cache-refreshed"
            if (
                not force
                and marker.exists()
                and time.time() - marker.stat().st_mtime < self.refresh_seconds
            ):
                try:
                    commit = self._commit(repo, "refs/cache/default")
                    repository_last_refresh(repo, marker.stat().st_mtime)
                    return commit
                except RepositoryCacheError:
                    pass  # Verify against the remote and repair below.
            with repository_refresh("fetch" if marker.exists() else "clone"):
                try:
                    commit = self._refresh_refs(repo)
                except RepositoryIntegrityError as error:
                    logger.warning(
                        "Rebuilding repository cache for %s: %s", repo, error
                    )
                    with generations.replacement() as directory:
                        replacement = copy(self)
                        replacement.fixed_paths = {repo: directory / (repo + ".git")}
                        commit = replacement._refresh_refs(repo, verify=True)
                repository_last_refresh(repo, time.time())
                return commit

    def _refresh_refs(self, repo, *, verify=False):
        self._initialize(repo)
        advertised = self._run(
            repo, "ls-remote", "--symref", self._url(repo), "HEAD", network=True
        ).decode()
        branch = re.search(
            r"^ref: (refs/heads/[^\s]+)\s+HEAD$", advertised, re.MULTILINE
        )
        if not branch:
            raise RepositoryCacheError(
                f"Default branch could not be resolved for hotstar/{repo}."
            )
        path = self._repo(repo)
        integrity = path / "cache-verified"
        existing = (path / "cache-refreshed").exists()
        inspection_due = (
            not integrity.exists() or time.time() - integrity.stat().st_mtime >= 86400
        )
        if existing and inspection_due:
            self._run(
                repo, "fsck", "--connectivity-only", "--no-dangling", "--no-reflogs"
            )
        self._run(
            repo,
            "fetch",
            "--atomic",
            "--no-tags",
            "--no-prune",
            "--depth=1",
            self._url(repo),
            "+refs/heads/*:refs/remotes/origin/*",
            "+" + branch[1] + ":refs/cache/default",
            network=True,
        )
        commit = self._commit(repo, "refs/cache/default")
        try:
            self._run(repo, "cat-file", "-e", commit + "^{tree}")
        except RepositoryCacheError as error:
            raise RepositoryIntegrityError(
                f"Default commit tree unreadable for {repo}."
            ) from error
        if verify or not existing:
            self._run(
                repo, "fsck", "--connectivity-only", "--no-dangling", "--no-reflogs"
            )
        if verify or inspection_due:
            integrity.touch()
        if verify and not re.search(rf"^{commit}\s+HEAD$", advertised, re.MULTILINE):
            raise RepositoryCacheError(
                "Remote HEAD moved during rebuild; retrying next refresh."
            )
        (path / "cache-refreshed").write_text(branch[1] + "\n")
        return commit

    def _commit(self, repo: str, ref: str) -> str:
        commit = (
            self._run(repo, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
        )
        if not re.fullmatch("[0-9a-f]{40}", commit):
            raise RepositoryCacheError("Invalid resolved commit.")
        return commit

    def resolve(self, repo: str, ref: str = "HEAD") -> str:  # noqa: C901
        if self.read_only:
            if ref == "HEAD":
                return self._commit(repo, "refs/cache/default")
            if (
                not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}", ref)
                or ".." in ref
            ):
                raise RepositoryCacheError(
                    "Use HEAD, a commit SHA, or an exact branch/tag name."
                )
            if ref.startswith("refs/heads/"):
                candidates = [
                    "refs/remotes/origin/" + ref.removeprefix("refs/heads/"),
                    ref,
                ]
            elif re.fullmatch("[0-9a-fA-F]{7,40}", ref) or ref.startswith(
                ("refs/tags/", "refs/remotes/origin/")
            ):
                candidates = [ref]
            else:
                candidates = [
                    "refs/remotes/origin/" + ref,
                    "refs/heads/" + ref,
                    "refs/tags/" + ref,
                ]
            for candidate in candidates:
                try:
                    return self._commit(repo, candidate)
                except RepositoryCacheError:
                    continue
            raise RepositoryCacheError(
                "Revision is not cached; use remote readers. Investigation cache cannot fetch it."
            )
        if ref == "HEAD":
            return self.refresh(repo)
        if (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}", ref)
            or ".." in ref
            or "@{" in ref
        ):
            raise RepositoryCacheError(
                "Use HEAD, a commit SHA, or an exact branch/tag name."
            )
        with self._locked(repo):
            self._initialize(repo)
            local_candidates = (
                [ref]
                if re.fullmatch("[0-9a-fA-F]{7,40}", ref)
                or ref.startswith(("refs/heads/", "refs/tags/", "refs/remotes/origin/"))
                else [
                    "refs/tags/" + ref,
                    "refs/remotes/origin/" + ref,
                    "refs/heads/" + ref,
                ]
            )
            for candidate in local_candidates:
                try:
                    return self._commit(repo, candidate)
                except RepositoryCacheError:
                    continue
            if re.fullmatch("[0-9a-fA-F]{7,39}", ref):
                raise RepositoryCacheError(
                    "Uncached historical revisions require the full 40-character commit SHA."
                )
            candidates = (
                [ref]
                if ref.startswith(("refs/heads/", "refs/tags/"))
                or re.fullmatch("[0-9a-fA-F]{40}", ref)
                else (
                    ["refs/tags/" + ref, "refs/heads/" + ref]
                    if re.search(r"(^|/)v?\d+\.\d+", ref)
                    else ["refs/heads/" + ref, "refs/tags/" + ref]
                )
            )
            for candidate in candidates:
                refspec = (
                    f"+{candidate}:{candidate}"
                    if candidate.startswith(("refs/heads/", "refs/tags/"))
                    else candidate
                )
                try:
                    self._run(
                        repo,
                        "fetch",
                        "--no-tags",
                        "--depth=1",
                        self._url(repo),
                        refspec,
                        network=True,
                    )
                    commit = self._commit(
                        repo,
                        candidate
                        if candidate.startswith(("refs/heads/", "refs/tags/"))
                        else "FETCH_HEAD",
                    )
                    return commit
                except RepositoryCacheError:
                    continue
            raise RepositoryCacheError(
                f"Revision could not be fetched for hotstar/{repo}."
            )

    @staticmethod
    def validate_path(path: str, *, allow_empty: bool = False):
        if (
            (not path and not allow_empty)
            or path.startswith("/")
            or any(p in {".", "..", ".git"} for p in path.split("/"))
            or "\\" in path
            or "\x00" in path
        ):
            raise RepositoryCacheError("Use a safe repository-relative path.")

    def read_file(self, repo: str, commit: str, path: str) -> tuple[str, str]:
        self.validate_path(path)
        entry = self._run(repo, "ls-tree", "-z", commit, "--", ":(literal)" + path)
        if not entry or not entry.startswith((b"100644 ", b"100755 ")):
            raise RepositoryFileNotFound(
                f"No regular text file at {path} in commit {commit}."
            )
        spec = commit + ":" + path
        if int(self._run(repo, "cat-file", "-s", spec)) > 2_000_000:
            raise RepositoryCacheError("File exceeds the 2 MB text evidence limit.")
        body = self._run(repo, "show", spec)
        if b"\x00" in body:
            raise RepositoryCacheError("Binary files are not code evidence.")
        try:
            text = body.decode("utf-8")
        except UnicodeError as error:
            raise RepositoryCacheError("File is not UTF-8 text.") from error
        blob = self._run(repo, "rev-parse", spec).decode().strip()
        return text, blob

    def search(self, repo: str, commit: str, query: str, path: str = "") -> str:
        self.validate_path(path, allow_empty=True)
        paths = [":(literal)" + path] if path else []
        # Exclude wiki pages from ordinary implementation searches.
        if not path.startswith("wiki"):
            paths.extend([":(exclude)wiki/**", ":(exclude)**/wiki/**"])
        raw = self._run(
            repo,
            "grep",
            "-n",
            "-I",
            "-i",
            "-F",
            "-e",
            query,
            commit,
            "--",
            *paths,
            allowed_codes=(0, 1),
        ).decode("utf-8", errors="replace")
        lines = raw.splitlines()
        shown = [line[:600] for line in lines[:35]]
        return (
            f"Local Git cache: hotstar/{repo}; commit: {commit}\n"
            + (
                "\n".join(shown)
                if shown
                else "No literal matches in this revision and path."
            )
            + (
                f"\nShowing 35 of {len(lines)} matching lines; narrow the path or term."
                if len(lines) > 35
                else ""
            )
        )

    def list_files(
        self,
        repo: str,
        commit: str,
        path: str = "",
        pattern: str = "",
        offset: int = 0,
        limit: int = 100,
    ) -> dict:
        self.validate_path(path, allow_empty=True)
        if offset < 0 or not 1 <= limit <= 100:
            raise RepositoryCacheError(
                "Use a nonnegative offset and a limit between 1 and 100."
            )
        paths = ["--", ":(literal)" + path] if path else []
        raw = self._run(repo, "ls-tree", "-r", "-z", "--name-only", commit, *paths)
        files = [
            name.decode("utf-8", errors="replace")
            for name in raw.split(b"\x00")
            if name
        ]
        if pattern:
            files = [name for name in files if fnmatch.fnmatchcase(name, pattern)]
        selected = files[offset : offset + limit]
        return {
            "repo": "hotstar/" + repo,
            "commit": commit,
            "files": selected,
            "total_matches": len(files),
            "next_offset": offset + limit if offset + limit < len(files) else None,
        }

    def diff(self, repo: str, base: str, head: str, path: str = "") -> str:
        self.validate_path(path, allow_empty=True)
        paths = [":(literal)" + path] if path else []
        raw = self._run(
            repo,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
            "--unified=3",
            base,
            head,
            "--",
            *paths,
        ).decode("utf-8", errors="replace")
        return (
            f"Repo: hotstar/{repo}\nBase commit: {base}\nHead commit: {head}\n"
            + (raw[:12000] or "No differences in this scope.")
            + (
                "\nDiff shortened; narrow path to inspect the remaining changes."
                if len(raw) > 12000
                else ""
            )
        )

    def _initial_refresh_state(self):
        ready, stale = set(), set()
        for repo in APPROVED_REPOSITORIES:
            try:
                updated = (self._repo(repo) / "cache-refreshed").stat().st_mtime
            except FileNotFoundError:
                continue
            except (ValueError, OSError) as error:
                logger.warning("Could not inspect cache marker for %s: %s", repo, error)
                continue
            ready.add(repo)
            repository_last_refresh(repo, updated)
            if time.time() - updated >= self.refresh_seconds:
                stale.add(repo)
        return ready, stale

    def start(self):  # noqa: C901
        if self.read_only:
            raise RepositoryCacheError(
                "Only the internal refresh worker may start repository refreshes."
            )
        if self._worker is not None:
            return
        ready_repos, stale = self._initial_refresh_state()
        repository_counts(len(ready_repos), len(APPROVED_REPOSITORIES), len(stale))

        def refresh_all():
            while not self._stop.is_set():
                ready = 0
                for repo in APPROVED_REPOSITORIES:
                    if self._stop.is_set():
                        return
                    try:
                        self.refresh(repo)
                        ready += 1
                        stale.discard(repo)
                        ready_repos.add(repo)
                        repository_counts(
                            len(ready_repos), len(APPROVED_REPOSITORIES), len(stale)
                        )
                    except (ValueError, OSError) as error:
                        try:
                            self._commit(repo, "refs/cache/default")
                            ready_repos.add(repo)
                            stale.add(repo)
                        except (ValueError, OSError):
                            ready_repos.discard(repo)
                            stale.discard(repo)
                        repository_counts(
                            len(ready_repos), len(APPROVED_REPOSITORIES), len(stale)
                        )
                        logger.warning(
                            "Repository cache refresh repo=hotstar/%s: %s",
                            repo,
                            _git_diagnostic(str(error), self._token),
                        )
                logger.debug(
                    "Repository cache refresh complete: %d/%d repositories ready",
                    ready,
                    len(APPROVED_REPOSITORIES),
                )
                self._stop.wait(self.refresh_seconds)

        self._worker = threading.Thread(
            target=refresh_all, name="repository-cache", daemon=True
        )
        self._worker.start()

    def close(self):
        self._stop.set()
        if self._worker and self._worker is not threading.current_thread():
            self._worker.join(timeout=6)
