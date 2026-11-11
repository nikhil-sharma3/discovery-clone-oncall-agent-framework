import logging
import time
from typing import List, Tuple

from src.config import DbConfig
from src.db.connection import ConnectionPool
from src.services.metrics import track_db_call

logger = logging.getLogger(__name__)


class QueryTimeoutError(Exception):
    pass


class SQLExecutor:
    def __init__(
        self,
        db_config: DbConfig,
        query_timeout_seconds: int = 30,
        max_result_rows: int = 50,
    ):
        self._timeout = query_timeout_seconds
        self._max_rows = max_result_rows
        self._db_key = db_config.key
        self._pool = ConnectionPool(db_config, query_timeout_seconds)

    def execute(self, sql: str) -> Tuple[List[str], List[tuple], float, bool]:
        conn = self._pool.getconn()
        try:
            cursor = conn.cursor()
            t0 = time.monotonic()
            try:
                cursor.execute(sql)
            except Exception as e:
                track_db_call(self._db_key, "failure", time.monotonic() - t0)
                err_msg = str(e).lower()
                if any(
                    marker in err_msg
                    for marker in (
                        "timeout",
                        "timed out",
                        "querycanceled",
                        "statement timeout",
                        "canceling statement",
                    )
                ):
                    raise QueryTimeoutError(
                        f"Query timed out after {self._timeout}s"
                    ) from e
                raise
            elapsed_seconds = time.monotonic() - t0
            elapsed_ms = elapsed_seconds * 1000

            columns = (
                [desc[0] for desc in cursor.description] if cursor.description else []
            )
            rows = cursor.fetchmany(self._max_rows + 1)
            rows = [tuple(r) for r in rows]

            truncated = len(rows) > self._max_rows
            if truncated:
                rows = rows[: self._max_rows]

            cursor.close()
            track_db_call(self._db_key, "success", elapsed_seconds)
            logger.info(
                "[sql] query executed in %.0fms, %d rows (truncated=%s)",
                elapsed_ms,
                len(rows),
                truncated,
            )
            return columns, rows, elapsed_ms, truncated
        finally:
            conn.close()

    def warmup(self) -> None:
        self._pool.warmup()
