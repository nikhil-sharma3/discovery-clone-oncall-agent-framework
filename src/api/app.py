"""Flask application factory for the Core On-call Agent API."""

import logging

from src.agents.db_registry import DBRegistry
from src.agents.orchestrator_agent import OrchestratorAgent
from src.api.middleware import setup_middleware
from src.api.routes import register_routes
from src.api.types import AgentFlask
from src.config import Config
from src.db.database import (
    create_postgres_engine,
    get_session_factory,
    initialize_postgres_schema,
)
from src.llm.agents_provider import create_agents_provider
from src.services.audit.query_audit_log import QueryAuditLog
from src.services.disabled_persistence import (
    DisabledAuditLog,
    DisabledMemoryManager,
    DisabledRateLimiter,
)
from src.services.launchdarkly.launchdarkly_service import LaunchDarklyService
from src.services.llm.bifrost_embedding import BifrostEmbeddingFunction
from src.services.llm.token_rate_limiter import TokenRateLimiter
from src.services.memory.memory_db_manager import MemoryDbManager
from src.services.service_container import ServiceContainer

logger = logging.getLogger(__name__)


def create_app(config: Config) -> AgentFlask:
    app = AgentFlask(__name__)
    if config.database_enabled and not config.postgres:
        raise ValueError(
            "DATABASE_ENABLED=true requires POSTGRES_HOST and related credentials"
        )

    launchdarkly_service = LaunchDarklyService(
        sdk_key=config.launchdarkly_sdk_key,
        enabled=bool(config.launchdarkly_sdk_key),
    )
    config.apply_llm_overrides(launchdarkly_service)

    llm = create_agents_provider(config)
    session_factory = None
    if config.database_enabled:
        assert config.postgres is not None
        engine = create_postgres_engine(
            host=config.postgres.host,
            port=config.postgres.port,
            database=config.postgres.database,
            user=config.postgres.user,
            password=config.postgres.password,
            ssl_mode=config.postgres.ssl_mode,
        )
        initialize_postgres_schema(engine)
        session_factory = get_session_factory(engine)
        embedding_fn = BifrostEmbeddingFunction(
            base_url=config.llm.embedding_base_url,
            api_key=config.llm.api_key,
            model_id=config.llm.embedding_model_id,
            api_key_header=config.llm.api_key_header,
            dimensions=config.llm.embedding_dimensions,
            timeout_seconds=config.llm.embedding_timeout_seconds,
        )
        memory_db_manager = MemoryDbManager(
            session_factory=session_factory,
            embedding_fn=embedding_fn,
        )
        audit_log = QueryAuditLog(session_factory)
        rate_limiter = TokenRateLimiter(
            session_factory,
            launchdarkly_service=launchdarkly_service,
            enabled=config.token_rate_limit_enabled,
        )
    else:
        memory_db_manager = DisabledMemoryManager()
        audit_log = DisabledAuditLog()
        rate_limiter = DisabledRateLimiter()
        logger.info(
            (
                "Database disabled: no connections, "
                "embeddings, persistent audit, learning or "
                "hourly limiter; request token budgets remain "
                "active"
            )
        )
    memory_db = memory_db_manager.get()
    registry = DBRegistry(config=config)
    agent = OrchestratorAgent(
        config=config,
        registry=registry,
        llm=llm,
        memory_db=memory_db,
    )
    services = ServiceContainer(
        config=config,
        registry=registry,
        agent=agent,
        launchdarkly=launchdarkly_service,
        memory_db_manager=memory_db_manager,
        audit_log=audit_log,
        rate_limiter=rate_limiter,
        llm=llm,
        session_factory=session_factory,
    )
    app.services = services

    setup_middleware(app)

    register_routes(app)
    services.async_jobs = app.extensions.get("core_query_jobs")

    logger.info(
        "✅ API initialized with %d endpoints", len(app.url_map._rules_by_endpoint)
    )
    return app
