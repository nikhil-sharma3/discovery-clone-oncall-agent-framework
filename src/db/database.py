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
    url = URL.create(
        "postgresql+psycopg",
        username=user,
        password=password,
        host=host,
        port=port,
        database=database,
    )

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
    """Initialize base schema and apply unapplied migrations under one DB lock."""
    root = Path(__file__).resolve().parents[2]
    schema = (root / "schema.sql").read_text()
    migration_dir = root / "migrations" / "versions"
    if not migration_dir.is_dir():
        raise FileNotFoundError(
            f"Database migrations directory missing: {migration_dir}"
        )
    migration_files = sorted(migration_dir.glob("*.sql"))
    with engine.begin() as connection:
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(33954001)")
        with connection.connection.driver_connection.cursor() as cursor:
            # The trusted base schema contains multiple DDL statements.
            cursor.execute(schema, prepare=False)
            for migration_path in migration_files:
                version = migration_path.stem
                cursor.execute(
                    "SELECT 1 FROM schema_migrations WHERE version = %s", (version,)
                )
                if cursor.fetchone() is not None:
                    continue
                migration_sql = migration_path.read_text()
                cursor.execute(migration_sql, prepare=False)
                cursor.execute(
                    "INSERT INTO schema_migrations (version, description) "
                    "VALUES (%s, %s)",
                    (version, version),
                )
                logger.info("Applied PostgreSQL migration %s", version)
    logger.info("PostgreSQL schema and migrations are up to date")


def get_session_factory(engine) -> sessionmaker:
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)
