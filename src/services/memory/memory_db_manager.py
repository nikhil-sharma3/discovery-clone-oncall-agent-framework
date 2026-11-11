"""Memory DB Manager — single PostgreSQL connection for all agent memory."""

import logging

from src.services.memory.agent_memory_postgres import AgentMemoryPostgres

logger = logging.getLogger(__name__)


class MemoryDbManager:
    def __init__(
        self,
        session_factory,
        embedding_fn,
    ):
        self._memory_db = AgentMemoryPostgres(
            session_factory=session_factory,
            embedding_function=embedding_fn,
            similarity_threshold=0.7,
        )
        logger.info("[memory_db] initialized (shared across all db_keys)")

    def get(self) -> AgentMemoryPostgres:
        return self._memory_db
