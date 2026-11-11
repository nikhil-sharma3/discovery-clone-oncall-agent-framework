"""Persistence and semantic retrieval for successful SQL tool usage."""

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select

from src.db.models import AgentMemory
from src.services.memory.postgres_memory_base import PostgresMemoryRepository

logger = logging.getLogger(__name__)

_DEDUP_SIMILARITY = 0.6


@dataclass(frozen=True)
class ToolMemorySearchResult:
    """SQL arguments retrieved from a similar successful tool usage."""

    args: dict[str, Any]
    similarity_score: float


class ToolMemoryPostgres(PostgresMemoryRepository):
    """Store and retrieve successful SQL examples."""

    def save_tool_usage(
        self,
        question: str,
        tool_name: str,
        args: dict[str, Any],
        db_key: str,
    ) -> None:
        embedding = self._embed_one(question)
        distance = AgentMemory.embedding_query.cosine_distance(embedding)

        with self._transaction() as session:
            lock_key = f"tool-memory:{db_key}:{tool_name}"
            session.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(lock_key)))
            )
            duplicate = session.execute(
                select(AgentMemory.memory_id)
                .where(
                    AgentMemory.database_key == db_key,
                    AgentMemory.memory_type == "tool",
                    AgentMemory.tool_name == tool_name,
                    AgentMemory.success.is_(True),
                    distance < 1 - _DEDUP_SIMILARITY,
                )
                .order_by(distance)
                .limit(1)
            ).first()
            if duplicate:
                logger.debug(
                    "[agent_memory_pg] skipped similar tool memory: "
                    "db=%s, tool=%s",
                    db_key,
                    tool_name,
                )
                return

            session.add(
                AgentMemory(
                    database_key=db_key,
                    memory_type="tool",
                    embedding_query=embedding,
                    tool_name=tool_name,
                    args_json=args,
                    success=True,
                )
            )

    def search_similar_usage(
        self,
        question: str,
        db_key: str,
        *,
        limit: int = 10,
        similarity_threshold: float | None = None,
        tool_name_filter: str | None = None,
    ) -> list[ToolMemorySearchResult]:
        threshold = (
            self.similarity_threshold
            if similarity_threshold is None
            else similarity_threshold
        )
        limit = self._bounded_limit(limit)
        embedding = self._embed_one(question)
        distance = AgentMemory.embedding_query.cosine_distance(embedding)
        similarity = (1 - distance).label("similarity")
        filters = [
            AgentMemory.database_key == db_key,
            AgentMemory.memory_type == "tool",
            AgentMemory.success.is_(True),
            distance < 1 - threshold,
        ]
        if tool_name_filter:
            filters.append(AgentMemory.tool_name == tool_name_filter)

        logger.debug(
            "[semantic_query] tool search: db=%s, question=%r, "
            "threshold=%s, limit=%s, tool_filter=%s",
            db_key,
            question,
            threshold,
            limit,
            tool_name_filter,
        )
        with self._session() as session:
            rows = session.execute(
                select(AgentMemory.args_json, similarity)
                .where(*filters)
                .order_by(distance)
                .limit(limit)
            ).all()

        results = [
            ToolMemorySearchResult(
                args=row.args_json or {},
                similarity_score=float(row.similarity),
            )
            for row in rows
        ]
        logger.debug(
            "[agent_memory_pg] search_similar_usage: found %d results",
            len(results),
        )
        return results
