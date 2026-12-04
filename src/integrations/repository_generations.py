"""Publish verified bare repositories without moving a reader's object database."""

import fcntl
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path


class RepositoryGenerations:
    def __init__(self, root: Path, repo: str):
        self.legacy = root / (repo + ".git")
        self.directory = root / ".generations" / repo
        self.pointer = self.directory / "active"
        if self.directory.parent.is_symlink() or self.directory.is_symlink():
            raise OSError("Refusing symbolic link in repository generation directory")

    def active(self) -> Path:
        try:
            generation = self.pointer.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return self.legacy
        if not re.fullmatch("[0-9a-f]{32}", generation):
            raise ValueError("Invalid repository cache generation")
        path = self.directory / generation
        if path.is_symlink():
            raise OSError("Refusing symbolic link for repository generation")
        return path / self.legacy.name

    @contextmanager
    def replacement(self):
        """Caller holds the repository writer lock. Publish only on success."""
        generation = uuid.uuid4().hex
        staging = self.directory / generation
        staging.mkdir(parents=True, mode=0o700)
        try:
            yield staging
            pending = self.directory / "active.tmp"
            with pending.open("w", encoding="ascii") as stream:
                stream.write(generation)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, self.pointer)
            directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if self.active().parent != staging:
                shutil.rmtree(staging, ignore_errors=True)

    @contextmanager
    def lease(self):
        # Recheck the pointer under the lease, in case a publisher retired this
        # directory between reading the pointer and acquiring the directory lock.
        while True:
            path = self.active()
            try:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                if path != self.active():
                    continue
                yield None
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                if path == self.active():
                    yield path
                    return
            finally:
                os.close(fd)

    def collect(self):
        """Under the writer lock, remove abandoned builds and unused retired generations."""
        if not self.directory.exists():
            return
        active = self.active()
        if active != self.legacy:
            self._remove_unused(self.legacy)
        for generation in self.directory.iterdir():
            if (
                re.fullmatch("[0-9a-f]{32}", generation.name)
                and generation != active.parent
            ):
                if generation.is_symlink():
                    continue
                path = generation / self.legacy.name
                if self._remove_unused(path):
                    generation.rmdir()

    @staticmethod
    def _remove_unused(path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return True
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            shutil.rmtree(path)
            return True
        finally:
            os.close(fd)
