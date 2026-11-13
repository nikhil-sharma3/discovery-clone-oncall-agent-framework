"""CRUD and semantic retrieval for agent learnings."""

import logging
from typing import Any, cast

from sqlalchemy import delete, func, select

from src.agents.tools.learning_facts import fact_metadata, facts_content
from src.db.models import AgentMemory
from src.services.memory.postgres_memory_base import PostgresMemoryRepository

logger = logging.getLogger(__name__)

KNOWLEDGE_DB_KEY = "agent"
_VALID_STATUSES = frozenset({"approved", "rejected"})


class LearningRepository(PostgresMemoryRepository):
    """Manage pending, approved, and rejected agent learnings."""

    def save_learning(
        self,
        title: str,
        content: str,
        category: str,
        db_key: str,
        when_to_use: str = "",
        facts: list[dict] | None = None,
    ) -> str:
        provenance = fact_metadata(facts)
        assert facts is not None
        content = "Observed at: " + provenance["observed_at"] + "\n" + facts_content(facts, include_quotes=False)
        embed_text = f"{title}\n{when_to_use}" if when_to_use else title
        record = AgentMemory(
            database_key=db_key,
            memory_type="knowledge",
            context_type=category,
            embedding_query=self._embed_one(embed_text),
            question=title,
            content=content,
            metadata_json={"status": "pending", "when_to_use": when_to_use, **provenance},
        )

        with self._transaction() as session:
            session.add(record)
            session.flush()
            memory_id = str(record.memory_id)

        logger.info(
            "[agent_memory_pg] saved learning (pending): db=%s, title=%s, id=%s",
            db_key,
            title[:60],
            memory_id,
        )
        return memory_id

    def search_knowledge(
        self,
        query: str,
        db_key: str | None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        limit = self._bounded_limit(limit)
        embedding = self._embed_one(query)
        distance = AgentMemory.embedding_query.cosine_distance(embedding)
        similarity = (1 - distance).label("similarity")

        logger.debug(
            "[semantic_query] knowledge search: db=%s, query=%r, threshold=%s, limit=%s",
            db_key,
            query,
            self.similarity_threshold,
            limit,
        )
        filters = [
            AgentMemory.memory_type == "knowledge",
            AgentMemory.metadata_json["status"].astext == "approved",
            AgentMemory.metadata_json["evidence_checked"].astext == "true",
            distance < 1 - self.similarity_threshold,
        ]
        if db_key:
            filters.append(AgentMemory.database_key == db_key)

        with self._session() as session:
            rows = session.execute(
                select(
                    AgentMemory.memory_id,
                    AgentMemory.question,
                    AgentMemory.content,
                    AgentMemory.context_type,
                    similarity,
                )
                .where(*filters)
                .order_by(distance)
                .limit(limit)
            ).all()

        results = [
            {
                "memory_id": str(row.memory_id),
                "title": row.question,
                "content": row.content,
                "category": row.context_type,
                "similarity": float(row.similarity),
            }
            for row in rows
        ]
        logger.debug(
            "[agent_memory_pg] search_knowledge: found %d approved articles",
            len(results),
        )
        return results

    def update_learning_status(self, memory_id: str, status: str) -> bool:
        if status not in _VALID_STATUSES:
            raise ValueError(f"Invalid status: {status}. Must be 'approved' or 'rejected'.")

        with self._transaction() as session:
            record = session.execute(
                select(AgentMemory)
                .where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
                .with_for_update()
            ).scalar_one_or_none()
            if record is None:
                logger.warning(
                    "[agent_memory_pg] learning not found for status update: id=%s",
                    memory_id,
                )
                return False

            metadata = dict(cast(dict[str, Any] | None, record.metadata_json) or {})
            if status == "approved" and not metadata.get("evidence_checked"):
                raise ValueError("Legacy learning has no checked investigation evidence; repropose it from source facts")
            metadata["status"] = status
            record.metadata_json = cast(Any, metadata)

        logger.info(
            "[agent_memory_pg] learning status updated: id=%s, status=%s",
            memory_id,
            status,
        )
        return True

    def list_learnings(
        self,
        status: str | None = None,
        db_key: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        limit = self._bounded_limit(limit, maximum=200)
        offset = max(0, int(offset))
        filters = [AgentMemory.memory_type == "knowledge"]
        if status:
            filters.append(AgentMemory.metadata_json["status"].astext == status)
        if status == "approved":
            filters.append(AgentMemory.metadata_json["evidence_checked"].astext == "true")
        if db_key:
            filters.append(AgentMemory.database_key == db_key)

        status_column = AgentMemory.metadata_json["status"].astext.label("status")
        when_column = AgentMemory.metadata_json["when_to_use"].astext.label("when_to_use")
        with self._session() as session:
            total = session.scalar(select(func.count()).select_from(AgentMemory).where(*filters)) or 0
            rows = session.execute(
                select(
                    AgentMemory.memory_id,
                    AgentMemory.question,
                    AgentMemory.content,
                    AgentMemory.context_type,
                    AgentMemory.database_key,
                    status_column,
                    when_column,
                    AgentMemory.created_at,
                    AgentMemory.metadata_json,
                )
                .where(*filters)
                .order_by(AgentMemory.created_at.desc())
                .limit(limit)
                .offset(offset)
            ).all()

        learnings = [
            {
                "memory_id": str(row.memory_id),
                "title": row.question,
                "content": row.content,
                "category": row.context_type,
                "db_key": row.database_key,
                "status": row.status,
                "when_to_use": row.when_to_use or "",
                "created_at": (row.created_at.isoformat() if row.created_at else None),
                "provenance": row.metadata_json or {},
            }
            for row in rows
        ]
        return learnings, total

    def delete_learning(self, memory_id: str) -> bool:
        with self._transaction() as session:
            result = session.execute(
                delete(AgentMemory).where(
                    AgentMemory.memory_id == memory_id,
                    AgentMemory.memory_type == "knowledge",
                )
            )
            deleted = getattr(result, "rowcount", 0) > 0

        if deleted:
            logger.info("[agent_memory_pg] deleted learning: id=%s", memory_id)
        return deleted
