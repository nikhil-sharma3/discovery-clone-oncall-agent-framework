"""
DBRegistry — holds one SQLExecutor per DB key.
Wired up at startup; passed to OrchestratorAgent for routing + execution.
"""

import logging
from dataclasses import dataclass

from src.config import Config, DbConfig
from src.services.sql.sql_executor import SQLExecutor

logger = logging.getLogger(__name__)


@dataclass
class DBInstance:
    db_config: DbConfig
    executor: SQLExecutor


class DBRegistry:
    def __init__(self, config: Config):
        self.config = config
        self._instances: dict[str, DBInstance] = {}
        for db_cfg in config.databases if config.database_enabled else []:
            self._build(db_cfg)

    def _build(self, db_cfg: DbConfig) -> None:
        executor = SQLExecutor(
            db_cfg,
            query_timeout_seconds=db_cfg.query_timeout_seconds,
            max_result_rows=db_cfg.max_result_rows,
        )
        self._instances[db_cfg.key] = DBInstance(
            db_config=db_cfg,
            executor=executor,
        )
        logger.info("DBRegistry: registered db=%s", db_cfg.key)

    def get(self, key: str) -> DBInstance:
        if key not in self._instances:
            raise KeyError(f"No DB registered for key: {key}")
        return self._instances[key]

    def keys(self) -> list[str]:
        return list(self._instances.keys())
