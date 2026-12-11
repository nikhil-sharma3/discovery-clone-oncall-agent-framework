from __future__ import annotations

import logging

from src.settings import setting

_PROMPT_DEBUG_LOGGERS = (
    "src.llm.openai_client",
    "src.llm.agents_provider",
    "src.services.core.native_sql_backend",
)

# External libraries whose INFO/DEBUG chatter isn't useful at our log level.
_QUIET_LOGGERS = (
    "werkzeug",
    "httpx",
    "httpcore",
    "openai",
    "mcp",
    "slack_sdk",
    "urllib3",
)


class BoundedFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        if len(message) <= 8192:
            return message
        return message[:4096] + "\n[log entry shortened]\n" + message[-4000:]


def configure_logging() -> None:
    log_level = setting("LOG_LEVEL", "INFO").upper()
    if log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        log_level = "INFO"

    if setting("LOG_PROMPTS", "false").lower() in ("true", "1", "yes"):
        for name in _PROMPT_DEBUG_LOGGERS:
            logging.getLogger(name).setLevel(logging.DEBUG)

    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger().setLevel(getattr(logging, log_level))
    for handler in logging.getLogger().handlers:
        handler.setFormatter(
            BoundedFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )

    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(
            logging.ERROR if name == "werkzeug" else logging.WARNING
        )
