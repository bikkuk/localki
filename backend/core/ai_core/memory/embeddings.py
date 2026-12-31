from __future__ import annotations
import logging
from typing import Iterable
import httpx

from app.core.ollama_guard import assert_embed_input_fits

logger = logging.getLogger(__name__)


class OllamaEmbeddingClient:
    def __init__(self, base_url: str, model: str, batch_size: int = 32):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.batch_size = batch_size

    def embed_texts(self, texts: Iterable[str]) -> list[list[float]]:
        """Embed a list of texts. Empty strings are replaced with a single space
        to avoid Ollama errors; the chunker guarantees no empty chunks reach here
        under normal operation."""
        text_list = [t if t.strip() else " " for t in texts]
        if not text_list:
            return []

        # Ollama accepts oversized embedding input and silently drops the tail
        # (verified 0.32.5) — the resulting vector no longer represents the
        # text that gets stored next to it, which degrades retrieval with no
        # error anywhere. Refuse instead.
        assert_embed_input_fits(text_list, "OllamaEmbeddingClient.embed_texts")

        all_embeddings: list[list[float]] = []

        with httpx.Client(timeout=300.0) as client:
            for i in range(0, len(text_list), self.batch_size):
                batch = text_list[i : i + self.batch_size]
                try:
                    resp = client.post(
                        f"{self.base_url}/api/embed",
                        json={"model": self.model, "input": batch},
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    if "embeddings" in data:
                        all_embeddings.extend(data["embeddings"])
                        continue
                except Exception as exc:
                    # The legacy per-text fallback below exists for servers
                    # without /api/embed. Reaching it for any other reason used
                    # to be invisible; log so a batch endpoint that starts
                    # failing shows up instead of quietly halving throughput.
                    logger.warning(
                        "Batch-Embedding ueber /api/embed fehlgeschlagen (%s) — "
                        "Fallback auf /api/embeddings.", exc,
                    )

                # Fallback: sequential with legacy endpoint
                for text in batch:
                    resp = client.post(
                        f"{self.base_url}/api/embeddings",
                        json={"model": self.model, "prompt": text},
                    )
                    resp.raise_for_status()
                    vec = resp.json().get("embedding")
                    if not isinstance(vec, list):
                        raise RuntimeError("invalid embedding response")
                    all_embeddings.append(vec)

        return all_embeddings

    def embed_query(self, query: str) -> list[float]:
        return self.embed_texts([query])[0]
