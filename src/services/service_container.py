"""Central service container for dependency injection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.agents.db_registry import DBRegistry
from src.agents.orchestrator_agent import OrchestratorAgent
from src.config import Config
from src.llm.openai_client import OpenAIClients
from src.services.launchdarkly.launchdarkly_service import LaunchDarklyService

if TYPE_CHECKING:
    from sqlalchemy.orm import sessionmaker

    from src.services.audit.query_audit_log import QueryAuditLog
    from src.services.disabled_persistence import (
        DisabledAuditLog,
        DisabledMemoryManager,
        DisabledRateLimiter,
    )
    from src.services.llm.token_rate_limiter import TokenRateLimiter
    from src.services.memory.memory_db_manager import MemoryDbManager


@dataclass
class ServiceContainer:
    config: Config
    registry: DBRegistry
    agent: OrchestratorAgent
    launchdarkly: LaunchDarklyService
    memory_db_manager: MemoryDbManager | DisabledMemoryManager
    audit_log: QueryAuditLog | DisabledAuditLog
    rate_limiter: TokenRateLimiter | DisabledRateLimiter
    llm: OpenAIClients
    session_factory: sessionmaker | None
    async_jobs: Any = None
