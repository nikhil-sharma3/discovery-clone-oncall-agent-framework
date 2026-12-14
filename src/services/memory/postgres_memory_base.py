"""Shared infrastructure for PostgreSQL-backed memory repositories."""

import logging
import threading
from collections import OrderedDict
from contextlib import contextmanager
from typing import Callable, Iterator

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

EmbeddingFunction = Callable[[list[str]], list[list[float]]]
_EMBED_CACHE_MAX_ENTRIES = 512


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
        self._embed_cache: OrderedDict[str, list[float]] = OrderedDict()
        self._embed_cache_lock = threading.Lock()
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
        cache = getattr(self, "_embed_cache", None)
        lock = getattr(self, "_embed_cache_lock", None)
        if cache is None or lock is None:
            embeddings = self.embedding_function(texts)
            if len(embeddings) != len(texts):
                raise RuntimeError(
                    f"Embedding result count mismatch: expected={len(texts)} actual={len(embeddings)}"
                )
            return embeddings

        results: list[list[float] | None] = [None] * len(texts)
        missing_indices: list[int] = []
        missing_texts: list[str] = []
        normalized_keys: list[str] = []

        with lock:
            for idx, text in enumerate(texts):
                key = " ".join((text or "").split())
                normalized_keys.append(key)
                cached = cache.get(key)
                if cached is not None:
                    cache.move_to_end(key)
                    results[idx] = cached
                else:
                    missing_indices.append(idx)
                    missing_texts.append(text)

        if missing_texts:
            computed = self.embedding_function(missing_texts)
            if len(computed) != len(missing_texts):
                raise RuntimeError(
                    f"Embedding result count mismatch: expected={len(missing_texts)} actual={len(computed)}"
                )
            with lock:
                for idx, emb in zip(missing_indices, computed):
                    key = normalized_keys[idx]
                    cache[key] = emb
                    cache.move_to_end(key)
                    results[idx] = emb
                while len(cache) > _EMBED_CACHE_MAX_ENTRIES:
                    cache.popitem(last=False)

        return [emb for emb in results if emb is not None]

    @staticmethod
    def _bounded_limit(limit: int, maximum: int = 50) -> int:
        return max(1, min(int(limit), maximum))
