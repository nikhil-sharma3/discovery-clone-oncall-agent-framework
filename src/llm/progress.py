"""Best-effort progress reporting and cooperative/preemptive cancellation."""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]


class JobAbortedError(Exception):
    """Raised when an in-flight investigation job is aborted by the user."""


def is_abort_error(error: BaseException) -> bool:
    """True for JobAbortedError or JobAborted subclasses without cross-layer imports."""
    return isinstance(error, JobAbortedError) or any(
        cls.__name__ == "JobAborted" for cls in type(error).__mro__
    )


class JobCancelToken:
    """Thread-safe per-job cancellation signal with immediate abort callbacks."""

    def __init__(self) -> None:
        self.event = threading.Event()
        self._lock = threading.Lock()
        self._hooks: dict[int, Callable[[], None]] = {}
        self._next_id = 0

    def is_cancelled(self) -> bool:
        return self.event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.event.is_set():
            raise JobAbortedError("Aborted by user.")

    def register_hook(self, hook: Callable[[], None]) -> Callable[[], None]:
        """Register a quick non-blocking abort callback; fires immediately if cancelled."""
        with self._lock:
            already = self.event.is_set()
            if not already:
                self._next_id += 1
                token_id = self._next_id
                self._hooks[token_id] = hook
        if already:
            try:
                hook()
            except Exception:
                logger.debug("Cancel hook failed", exc_info=True)
            return lambda: None

        def unregister() -> None:
            with self._lock:
                self._hooks.pop(token_id, None)

        return unregister

    def cancel(self) -> None:
        with self._lock:
            if self.event.is_set():
                return
            self.event.set()
            hooks = list(self._hooks.values())
            self._hooks.clear()
        for hook in hooks:
            try:
                hook()
            except Exception:
                logger.debug("Cancel hook failed", exc_info=True)


_ACTIVE_CANCEL: ContextVar[JobCancelToken | None] = ContextVar(
    "active_job_cancel", default=None
)


def current_cancel_token() -> JobCancelToken | None:
    return _ACTIVE_CANCEL.get()


def get_cancel_token(request_state: dict[str, Any] | None = None) -> JobCancelToken | None:
    if isinstance(request_state, dict):
        token = request_state.get("_cancel_token")
        if isinstance(token, JobCancelToken):
            return token
    return _ACTIVE_CANCEL.get()


@contextmanager
def bind_cancel_token(token: JobCancelToken | None) -> Iterator[None]:
    ctx_token = _ACTIVE_CANCEL.set(token)
    try:
        yield
    finally:
        _ACTIVE_CANCEL.reset(ctx_token)


def is_job_cancelled(request_state: dict[str, Any] | None = None) -> bool:
    token = get_cancel_token(request_state)
    return token is not None and token.is_cancelled()


def raise_if_cancelled(request_state: dict[str, Any] | None = None) -> None:
    token = get_cancel_token(request_state)
    if token is not None:
        token.raise_if_cancelled()


def report_progress(
    callback: ProgressCallback | None, stage: str, message: str
) -> None:
    raise_if_cancelled()
    if callback is None:
        return
    try:
        callback({"type": "progress", "stage": stage, "message": message})
    except Exception as error:
        if is_abort_error(error):
            token = current_cancel_token()
            if token is not None:
                token.cancel()
            raise
        logger.debug("Progress callback failed", exc_info=True)
