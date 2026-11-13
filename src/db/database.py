import logging
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

logger = logging.getLogger(__name__)


def create_postgres_engine(
    host: str,
    port: int,
    database: str,
    user: str,
    password: str,
    ssl_mode: str = "prefer",
    **kwargs,
):
    url = URL.create("postgresql+psycopg", username=user, password=password, host=host, port=port, database=database)

    engine = create_engine(
        url,
        poolclass=QueuePool,
        pool_size=20,
        max_overflow=40,
        pool_pre_ping=True,
        echo=False,
        connect_args={
            "sslmode": ssl_mode,
            "connect_timeout": 30,
            "options": "-c statement_timeout=30000",  # 30s query timeout (ms)
        },
        **kwargs,
    )

    logger.info("✅ PostgreSQL engine created: %s:%d/%s", host, port, database)
    return engine


def initialize_postgres_schema(engine) -> None:
    """Initialize bundled additive DDL once at startup, serialized across pods."""
    schema = (Path(__file__).resolve().parents[2] / "schema.sql").read_text()
    with engine.begin() as connection:
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(33954001)")
        # No parameters/prepared statement: the trusted file contains multiple DDL statements.
        with connection.connection.driver_connection.cursor() as cursor:
            cursor.execute(schema, prepare=False)
    logger.info("PostgreSQL schema initialization complete")


def get_session_factory(engine) -> sessionmaker:
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)
