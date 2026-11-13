import logging

from sqlalchemy import create_engine, event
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

    def on_connect(dbapi_conn, _connection_record):
        with dbapi_conn.cursor() as cursor:
            cursor.execute("CREATE EXTENSION IF NOT EXISTS vector;")
            dbapi_conn.commit()

    event.listen(engine, "connect", on_connect)

    logger.info("✅ PostgreSQL engine created: %s:%d/%s", host, port, database)
    return engine


def get_session_factory(engine) -> sessionmaker:
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)
