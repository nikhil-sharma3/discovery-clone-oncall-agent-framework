import logging
import time
from typing import Any

import pymysql.cursors
from dbutils.pooled_db import PooledDB

from src.config import DbConfig

logger = logging.getLogger(__name__)


class ConnectionPool:
    _CREATORS = {
        "mysql": "pymysql",
        "postgresql": "psycopg",
        "postgres": "psycopg",
        "pg": "psycopg",
    }

    def __init__(self, db_config: DbConfig, query_timeout_seconds: int = 30):
        db_type = (getattr(db_config, "db_type", "mysql") or "mysql").lower()
        if db_type not in self._CREATORS:
            raise ValueError(f"Unsupported database type: {db_type}")
        creator_name = self._CREATORS[db_type]

        creator = __import__(creator_name, fromlist=[creator_name])

        kwargs: dict[str, Any] = dict(
            mincached=2,
            maxcached=10,
            maxconnections=20,
            blocking=True,
            host=db_config.host,
            port=db_config.port,
            user=db_config.user,
            password=db_config.password,
            connect_timeout=query_timeout_seconds,
        )
        if db_type in {"postgresql", "postgres", "pg"}:
            kwargs["dbname"] = db_config.db
            kwargs["options"] = f"-c statement_timeout={query_timeout_seconds * 1000}"
            kwargs["mincached"] = 0
        else:
            kwargs["database"] = db_config.db
            kwargs["read_timeout"] = query_timeout_seconds
            kwargs["cursorclass"] = pymysql.cursors.Cursor

        self._pool = PooledDB(creator=creator, **kwargs)
        logger.info(
            "Connection pool initialized (type=%s, host=%s, db=%s, user=%s)",
            db_type,
            db_config.host,
            db_config.db,
            db_config.user,
        )

    def getconn(self):
        return self._pool.connection()

    def warmup(self) -> None:
        start = time.monotonic()
        conn = self.getconn()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT 1")
            cursor.fetchone()
            cursor.close()
            logger.info(
                "Connection pool warmup complete in %.0fms",
                (time.monotonic() - start) * 1000,
            )
        finally:
            conn.close()
