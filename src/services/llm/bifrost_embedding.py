"""Bifrost embedding function for pgvector memory."""

from __future__ import annotations

import logging

import requests

logger = logging.getLogger(__name__)


class BifrostEmbeddingFunction:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str,
        api_key_header: str = "x-bf-vk",
        dimensions: int = 1024,
        timeout_seconds: float = 60,
    ):
        if not base_url:
            raise ValueError(
                "BIFROST_EMBEDDING_BASE_URL is required for Bifrost embeddings"
            )
        if not api_key:
            raise ValueError("BIFROST_LLM_API_KEY is required for Bifrost embeddings")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_id = model_id
        self.api_key_header = api_key_header
        self.dimensions = dimensions
        self.timeout_seconds = timeout_seconds
        self._session = requests.Session()
        logger.info(
            "[bifrost_embedding] initialized model=%s base_url=%s dimensions=%d",
            model_id,
            self.base_url,
            dimensions,
        )

    def __call__(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text or "") for text in texts]

    def _embed(self, text: str) -> list[float]:
        response = self._session.post(
            self.base_url,
            headers={
                "Content-Type": "application/json",
                self.api_key_header: self.api_key,
            },
            json=self._build_payload(text),
            timeout=self.timeout_seconds,
        )
        if not response.ok:
            raise RuntimeError(
                "Bifrost embedding request failed "
                f"status={response.status_code} body={response.text[:1000]!r}"
            )

        embedding = self._extract_embedding(response.json())
        if len(embedding) != self.dimensions:
            raise RuntimeError(
                "Bifrost embedding dimension mismatch: "
                f"expected={self.dimensions} actual={len(embedding)}"
            )
        return embedding

    def _build_payload(self, text: str) -> dict[str, str]:
        return {"model": self.model_id, "input": text}

    @staticmethod
    def _extract_embedding(data: dict[str, object]) -> list[float]:
        embedding = data.get("embedding")
        if isinstance(embedding, list):
            return [float(value) for value in embedding]

        embeddings = data.get("embeddings")
        if (
            isinstance(embeddings, list)
            and embeddings
            and isinstance(embeddings[0], list)
        ):
            return [float(value) for value in embeddings[0]]

        data_items = data.get("data")
        if isinstance(data_items, list) and data_items:
            item_embedding = data_items[0].get("embedding")
            if isinstance(item_embedding, list):
                return [float(value) for value in item_embedding]

        raise RuntimeError("Bifrost embedding response did not contain an embedding")
