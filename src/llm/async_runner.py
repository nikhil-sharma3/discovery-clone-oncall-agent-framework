"""Dedicated background event loop for async agent/LLM work.

The shared :class:`openai.AsyncOpenAI` client (installed once at app
startup via ``install_agents_provider``) keeps an httpx2 connection
pool whose locks and events are bound to whichever event loop created
the first connection. The openai-agents SDK's ``Runner.run_sync()``
helper calls ``asyncio.run(...)`` internally — which spins up a brand
new loop per call and closes it on return. After the first call closes
its loop, the AsyncClient's pooled connections carry ``asyncio.Event``
objects that are now bound to a dead loop. Every subsequent
``Runner.run_sync`` call creates yet another fresh loop, and the
``anyio`` ``Lock`` / ``Event`` primitives inside httpx2 raise
``RuntimeError: <Event> is bound to a different event loop`` as soon
as the new loop tries to reuse a pooled connection.

This module provides :func:`run_async` which submits the coroutine to
ONE long-lived event loop running in a dedicated background thread,
and blocks the caller until the result is ready. The shared
AsyncClient pool stays bound to that single loop for the lifetime of
the process, so connection reuse works correctly and no async event
primitives ever escape their owning loop.

Trade-offs:
- Async agent work shares one event loop. Independent tasks overlap while
  awaiting model/tool I/O; the investigation scheduler limits concurrency.
- Flask handlers remain synchronous (``def``) — they block on the
  dedicated loop via ``future.result()``.
- The background thread is daemonized so it dies with the process.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future
from typing import Any, Coroutine, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class _AsyncRunner:
    """One process-wide event loop, pinned to one background thread."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._start_lock = threading.Lock()

    def _ensure_started(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            return
        with self._start_lock:
            if self._loop is not None and not self._loop.is_closed():
                return
            loop = asyncio.new_event_loop()
            t = threading.Thread(
                target=self._run_loop_forever,
                args=(loop, self._ready),
                name="AsyncAgentRunner",
                daemon=True,
            )
            self._loop = loop
            self._thread = t
            self._ready.clear()
            t.start()
            self._ready.wait(timeout=10)
            if not self._loop.is_running():
                raise RuntimeError("AsyncRunner background loop failed to start")

    @staticmethod
    def _run_loop_forever(
        loop: asyncio.AbstractEventLoop, ready: threading.Event
    ) -> None:
        asyncio.set_event_loop(loop)
        ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    def submit(self, coro: Coroutine[Any, Any, T]) -> Future[T]:
        self._ensure_started()
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        """Submit ``coro`` to the shared loop; block until result is ready."""
        try:
            caller_loop = asyncio.get_running_loop()
        except RuntimeError:
            caller_loop = None
        # Loop objects can be visible from code running in another thread (for
        # example, startup work submitted through a ThreadPoolExecutor). Only
        # blocking from the thread that actually runs this loop deadlocks it.
        if caller_loop is self._loop and self._thread is threading.current_thread():
            coro.close()
            raise RuntimeError(
                "Cannot synchronously wait on the agent event loop; "
                "await the coroutine directly"
            )
        future = self.submit(coro)
        try:
            return future.result()
        finally:
            # Drop the reference to avoid unraisable warnings if the
            # coroutine raised before the caller awaited it.
            if not future.done():
                future.cancel()


_runner = _AsyncRunner()


def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine on the shared background loop and return its result.

    Use this instead of ``Runner.run_sync(...)`` whenever the agent
    call originates from synchronous code (Flask handlers, etc.) so the
    shared ``AsyncOpenAI`` client's connection pool stays bound to a
    single live event loop for the lifetime of the process.
    """
    return _runner.run(coro)


def submit_async(coro: Coroutine[Any, Any, T]) -> Future[T]:
    """Submit a coroutine to the shared loop without blocking the caller."""
    return _runner.submit(coro)
