"""Compatibility facade for the PostgreSQL memory repositories."""

from src.services.memory.context_memory_postgres import ContextMemoryPostgres
from src.services.memory.learning_repository import (
    KNOWLEDGE_DB_KEY,
    LearningRepository,
)
from src.services.memory.tool_memory_postgres import (
    ToolMemoryPostgres,
    ToolMemorySearchResult,
)

__all__ = [
    "AgentMemoryPostgres",
    "KNOWLEDGE_DB_KEY",
    "ToolMemorySearchResult",
]


class AgentMemoryPostgres(
    ToolMemoryPostgres,
    ContextMemoryPostgres,
    LearningRepository,
):
    pass
