"""CRUD and semantic retrieval for agent learnings."""

import logging
import re
from datetime import datetime, timezone
from typing import Any, cast

from sqlalchemy import delete, func, or_, select

from src.agents.tools.learning_facts import facts_content
from src.db.models import AgentMemory
from src.services.memory.learning_limits import (
    ExistingLearning,
    fingerprint,
    prepare_learning,
)
from src.services.memory.postgres_memory_base import PostgresMemoryRepository
from src.settings import setting

logger = logging.getLogger(__name__)

KNOWLEDGE_DB_KEY = "agent"
_VALID_STATUSES = frozenset({"approved", "rejected"})


def _approved_title(title: str) -> str:
    cleaned = re.sub(
        r"\b(?:possible|potential|unverified|inference)\b",
        "",
        title,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s*[([{]\s*[)\]}]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n-–—:;,.()[]{}")
    return cleaned or title


class LearningRepository(PostgresMemoryRepository):
    """Manage pending, approved, and rejected agent learnings."""

    @staticmethod
    def _existing(session, facts, db_key):
        row = session.execute(
            select(
                AgentMemory.memory_id,
                AgentMemory.metadata_json["status"].astext.label("status"),
            )
            .where(
                AgentMemory.memory_type == "knowledge",
                AgentMemory.database_key == db_key,
                AgentMemory.metadata_json["fingerprint"].astext
                == fingerprint(facts, db_key),
            )
            .limit(1)
        ).first()
        return {"memory_id": str(row.memory_id), "status": row.status} if row else None

    def find_learning_duplicate(self, facts, db_key):
        with self._session() as session:
            return self._existing(session, facts, db_key)

    def save_learning(
        self,
        title: str,
        content: str,
        category: str,
        db_key: str,
        when_to_use: str = "",
        facts: list[dict] | None = None,
    ) -> str:
        content, metadata = prepare_learning(
            title, facts, when_to_use, db_key, category
        )
        embed_text = f"{title}\n{when_to_use}" if when_to_use else title
        with self._transaction() as session:
            # Serialize proposals within a scope across pods, before embeddings or writes.
            lock_key = int.from_bytes(
                bytes.fromhex(fingerprint([], db_key))[:8], signed=True
            )
            session.execute(select(func.pg_advisory_xact_lock(lock_key)))
            existing = self._existing(session, facts, db_key)
            if existing:
                raise ExistingLearning(existing["memory_id"], existing["status"])
            pending = (
                session.scalar(
                    select(func.count())
                    .select_from(AgentMemory)
                    .where(
                        AgentMemory.memory_type == "knowledge",
                        AgentMemory.database_key == db_key,
                        AgentMemory.metadata_json["status"].astext == "pending",
                    )
                )
                or 0
            )
            cap = max(1, min(int(setting("LEARNING_MAX_PENDING", "500")), 5000))
            if pending >= cap:
                raise ValueError(
                    "Pending learning queue is full; review existing proposals before saving more"
                )
            record = AgentMemory(
                database_key=db_key,
                memory_type="knowledge",
                context_type=category,
                embedding_query=self._embed_one(embed_text),
                question=title,
                content=content,
                metadata_json=metadata,
            )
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

    def search_related_knowledge(
        self,
        memory_ids: list[str],
        db_key: str | None,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Expand approved semantic hits by one bounded hop through shared graph entities."""
        limit = self._bounded_limit(limit, maximum=10)
        seed_ids = [str(value) for value in memory_ids[:5]]
        if not seed_ids or limit < 1:
            return []
        filters = [
            AgentMemory.memory_type == "knowledge",
            AgentMemory.metadata_json["status"].astext == "approved",
            AgentMemory.metadata_json["evidence_checked"].astext == "true",
            AgentMemory.memory_id.notin_(seed_ids),
        ]
        if db_key:
            filters.append(AgentMemory.database_key == db_key)

        with self._session() as session:
            seeds = (
                session.execute(
                    select(AgentMemory.metadata_json).where(
                        AgentMemory.memory_id.in_(seed_ids),
                        AgentMemory.memory_type == "knowledge",
                        AgentMemory.metadata_json["status"].astext == "approved",
                        AgentMemory.metadata_json["evidence_checked"].astext == "true",
                    )
                )
                .scalars()
                .all()
            )
            entities = {}
            for metadata in seeds:
                for entity in (metadata or {}).get("graph_entities", []):
                    if (
                        isinstance(entity, dict)
                        and entity.get("name")
                        and entity.get("kind")
                    ):
                        key = (
                            str(entity["kind"]),
                            " ".join(str(entity["name"]).split()).casefold(),
                        )
                        entities[key] = {
                            "kind": key[0],
                            "name": str(entity["name"]).strip(),
                            "key": f"{key[0]}:{key[1]}",
                        }
            if not entities:
                return []

            entity_filters = [
                AgentMemory.metadata_json.contains(
                    {"graph_entities": [{"key": entity["key"]}]}
                )
                for entity in list(entities.values())[:24]
            ]
            rows = session.execute(
                select(
                    AgentMemory.memory_id,
                    AgentMemory.question,
                    AgentMemory.content,
                    AgentMemory.context_type,
                    AgentMemory.metadata_json,
                )
                .where(*filters, or_(*entity_filters))
                .order_by(AgentMemory.created_at.desc())
                .limit(min(limit * 3, 30))
            ).all()

        seed_keys = set(entities)
        results = []
        for row in rows:
            matched = [
                entity
                for entity in (row.metadata_json or {}).get("graph_entities", [])
                if isinstance(entity, dict)
                and (
                    str(entity.get("kind", "")),
                    " ".join(str(entity.get("name", "")).split()).casefold(),
                )
                in seed_keys
            ]
            results.append(
                {
                    "memory_id": str(row.memory_id),
                    "title": row.question,
                    "content": row.content,
                    "category": row.context_type,
                    "similarity": 0.0,
                    "graph_entities": matched,
                    "graph_related": True,
                    "graph_match_count": len(matched),
                }
            )
        return sorted(
            results,
            key=lambda item: item["graph_match_count"],
            reverse=True,
        )[:limit]

    def update_learning_status(self, memory_id: str, status: str) -> bool:
        if status not in _VALID_STATUSES:
            raise ValueError(
                f"Invalid status: {status}. Must be 'approved' or 'rejected'."
            )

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
                raise ValueError(
                    "Legacy learning has no checked investigation evidence; repropose it from source facts"
                )
            if status == "approved":
                facts = [
                    dict(fact)
                    for fact in metadata.get("facts", [])
                    if isinstance(fact, dict)
                ]
                for fact in facts:
                    if fact.get("kind") == "inference":
                        fact["proposed_kind"] = "inference"
                        fact["kind"] = "observation"
                    for citation in fact.get("evidence", []):
                        if citation.get("location") == "user_query":
                            source = dict(citation.get("source") or {})
                            source["status"] = "accepted_by_human_review"
                            citation["source"] = source
                metadata["facts"] = facts
                metadata["approved_at"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                record.question = _approved_title(record.question)
                record.content = (
                    f"Observed at: {metadata.get('observed_at', 'unknown')}\n"
                    + facts_content(facts, include_quotes=False)
                )
                when_to_use = str(metadata.get("when_to_use") or "")
                embed_text = (
                    f"{record.question}\n{when_to_use}"
                    if when_to_use
                    else record.question
                )
                record.embedding_query = self._embed_one(embed_text)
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
            filters.append(
                AgentMemory.metadata_json["evidence_checked"].astext == "true"
            )
        if db_key:
            filters.append(AgentMemory.database_key == db_key)

        status_column = AgentMemory.metadata_json["status"].astext.label("status")
        when_column = AgentMemory.metadata_json["when_to_use"].astext.label(
            "when_to_use"
        )
        with self._session() as session:
            total = (
                session.scalar(
                    select(func.count()).select_from(AgentMemory).where(*filters)
                )
                or 0
            )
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
