"""Shared infrastructure for PostgreSQL-backed memory repositories."""

import logging
from contextlib import contextmanager
from typing import Callable, Iterator

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

EmbeddingFunction = Callable[[list[str]], list[list[float]]]


class PostgresMemoryRepository:
    """Provide embeddings and managed SQLAlchemy sessions to memory stores."""

    def __init__(
        self,
        session_factory,
        embedding_function: EmbeddingFunction,
        similarity_threshold: float = 0.7,
    ) -> None:
        self.session_factory = session_factory
        self.embedding_function = embedding_function
        self.similarity_threshold = similarity_threshold
        logger.info(
            "[agent_memory_pg] initialized, threshold=%.2f",
            similarity_threshold,
        )

    @contextmanager
    def _session(self) -> Iterator[Session]:
        session = self.session_factory()
        try:
            yield session
        finally:
            session.close()

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        with self._session() as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    def _embed_one(self, text: str) -> list[float]:
        return self._embed_many([text])[0]

    def _embed_many(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        embeddings = self.embedding_function(texts)
        if len(embeddings) != len(texts):
            raise RuntimeError(
                "Embedding result count mismatch: "
                f"expected={len(texts)} actual={len(embeddings)}"
            )
        return embeddings

    @staticmethod
    def _bounded_limit(limit: int, maximum: int = 50) -> int:
        return max(1, min(int(limit), maximum))
