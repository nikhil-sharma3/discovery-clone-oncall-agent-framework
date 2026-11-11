from __future__ import annotations

import logging
import os

_PROMPT_DEBUG_LOGGERS = (
    "src.llm.openai_client",
    "src.llm.agents_provider",
    "src.services.core.native_sql_backend",
)

# External libraries whose INFO/DEBUG chatter isn't useful at our log level.
_QUIET_LOGGERS = (
    "werkzeug",
)


def configure_logging() -> None:
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        log_level = "INFO"

    if os.getenv("LOG_PROMPTS", "false").lower() in ("true", "1", "yes"):
        for name in _PROMPT_DEBUG_LOGGERS:
            logging.getLogger(name).setLevel(logging.DEBUG)

    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.ERROR)
