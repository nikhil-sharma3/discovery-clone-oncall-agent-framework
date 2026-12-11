"""Best-effort progress reporting for an in-flight query."""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]


def report_progress(
    callback: ProgressCallback | None, stage: str, message: str
) -> None:
    if callback is None:
        return
    try:
        callback({"type": "progress", "stage": stage, "message": message})
    except Exception:
        logger.debug("Progress callback failed", exc_info=True)
