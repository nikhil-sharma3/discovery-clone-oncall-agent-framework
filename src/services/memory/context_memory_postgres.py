"""Persistence and semantic retrieval for database schema context."""

import logging

from sqlalchemy import delete, func, select

from src.db.models import AgentMemory
from src.services.memory.postgres_memory_base import PostgresMemoryRepository

logger = logging.getLogger(__name__)


class ContextMemoryPostgres(PostgresMemoryRepository):
    """Store and retrieve embedded schema-context chunks."""

    def replace_text_memories_with_type(
        self,
        entries: list[tuple[str, str]],
        db_key: str,
        context_type: str,
    ) -> int:
        embeddings = self._embed_many(
            [embed_text for _content, embed_text in entries]
        )
        records = [
            AgentMemory(
                database_key=db_key,
                memory_type="text",
                context_type=context_type,
                embedding_query=embedding,
                content=content,
            )
            for (content, _embed_text), embedding in zip(entries, embeddings)
        ]

        with self._transaction() as session:
            lock_key = f"context-memory:{db_key}:{context_type}"
            session.execute(
                select(func.pg_advisory_xact_lock(func.hashtext(lock_key)))
            )
            session.execute(
                delete(AgentMemory).where(
                    AgentMemory.database_key == db_key,
                    AgentMemory.memory_type == "text",
                    AgentMemory.context_type == context_type,
                )
            )
            session.add_all(records)
        return len(records)

    def search_by_context_type(
        self,
        query: str,
        context_type: str,
        db_key: str,
        limit: int = 3,
    ) -> list[str]:
        limit = self._bounded_limit(limit)
        embedding = self._embed_one(query)
        distance = AgentMemory.embedding_query.cosine_distance(embedding)

        logger.debug(
            "[semantic_query] context search: db=%s, query=%r, "
            "context_type=%s, threshold=%s, limit=%s",
            db_key,
            query,
            context_type,
            self.similarity_threshold,
            limit,
        )
        with self._session() as session:
            rows = session.execute(
                select(AgentMemory.content)
                .where(
                    AgentMemory.database_key == db_key,
                    AgentMemory.memory_type == "text",
                    AgentMemory.context_type == context_type,
                    distance < 1 - self.similarity_threshold,
                )
                .order_by(distance)
                .limit(limit)
            ).all()
        return [row.content for row in rows]
