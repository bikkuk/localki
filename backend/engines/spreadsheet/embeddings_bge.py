"""
local_embeddings.py

Provides deterministic, fully local text embeddings for ChromaDB without any
model downloads or external services.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import threading
from collections import Counter
from typing import Sequence

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

from .engine_config import (
    get_bge_device,
    get_local_transformer_runtime_status,
    TorchRuntimeReadinessError,
    get_chroma_embedding_mode,
    get_embedding_model,
    get_preferred_torch_device,
    require_local_transformer_runtime,
)
from .runtime_observability import log_runtime_event

HASH_EMBED_DIM = max(64, int(os.getenv("LOCALKI_CHROMA_EMBED_DIM", "384")))
_TOKEN_RE = re.compile(r"[0-9A-Za-zÄÖÜäöüß]+", re.IGNORECASE)
_sentence_embedding_model = None
_sentence_embedding_model_lock = threading.Lock()
logger = logging.getLogger("local_embeddings")


class LocalBgeM3EmbeddingFunction:
    """ChromaDB embedding function backed by LocalKI's configured BGE-M3 model."""

    @staticmethod
    def name() -> str:
        return "local-bge-m3"

    def __call__(self, input: Sequence[str]) -> list[list[float]]:
        return embed_texts_locally(list(input))


def get_chroma_embedding_function() -> LocalBgeM3EmbeddingFunction:
    """Return the ChromaDB embedding function for LocalKI narrative chunks."""
    return LocalBgeM3EmbeddingFunction()


def _tokenize(text: str) -> list[str]:
    """Split text into lowercase alphanumeric tokens."""
    return _TOKEN_RE.findall(str(text).lower())


def _hash_slot(token: str, dimensions: int) -> tuple[int, float]:
    """Map a token into a stable vector index and sign."""
    digest = hashlib.sha1(token.encode("utf-8")).digest()
    index = int.from_bytes(digest[:4], "big") % dimensions
    sign = 1.0 if digest[4] % 2 == 0 else -1.0
    return index, sign


def _resolve_local_model_reference(model_reference: str, label: str) -> str:
    """Resolve a local model path or cached model identifier for offline-only loading."""
    if not model_reference:
        raise FileNotFoundError(f"Kein lokaler Pfad fuer das {label} konfiguriert.")

    candidate = os.path.expanduser(model_reference)
    if os.path.exists(candidate):
        return str(os.path.abspath(candidate))

    return model_reference


def _get_sentence_embedding_model():
    """Lazy-load the configured local BGE-M3 embedding model."""
    global _sentence_embedding_model
    if _sentence_embedding_model is None:
        with _sentence_embedding_model_lock:
            if _sentence_embedding_model is None:
                from FlagEmbedding import BGEM3FlagModel

                model_reference = _resolve_local_model_reference(
                    get_embedding_model(),
                    "Embedding-Modell",
                )
                device = "cuda:0" if get_bge_device() == "cuda" else "cpu"
                if device.startswith("cuda"):
                    try:
                        runtime_status = require_local_transformer_runtime("chroma_embeddings")
                    except TorchRuntimeReadinessError as exc:
                        log_runtime_event(
                            "local_embeddings",
                            "sentence_transformer_runtime_readiness",
                            str(exc.status.get("status", "not_ready")),
                            exc.status,
                            once_key="local_embeddings_runtime_readiness_failure",
                        )
                        raise
                else:
                    runtime_status = get_local_transformer_runtime_status("chroma_embeddings")
                logger.info("Lade lokales Embedding-Modell auf Gerät: %s", device)
                _sentence_embedding_model = BGEM3FlagModel(
                    model_reference,
                    use_fp16=device.startswith("cuda"),
                    device=device,
                )
                _sentence_embedding_model.model.to(device)
                log_runtime_event(
                    "local_embeddings",
                    "sentence_transformer_load",
                    "gpu_cuda" if device.startswith("cuda") else "cpu_only",
                    {
                        "model_reference": model_reference,
                        "device": device,
                        "purpose": "chroma_embeddings",
                        "runtime_status": runtime_status,
                    },
                    once_key=f"local_embeddings_load::{model_reference}::{device}",
                )
    return _sentence_embedding_model


def embed_text_locally(text: str, dimensions: int = HASH_EMBED_DIM) -> list[float]:
    """Create a normalized hashed bag-of-words embedding."""
    vector = [0.0] * dimensions
    counts = Counter(_tokenize(text))

    for token, count in counts.items():
        index, sign = _hash_slot(token, dimensions)
        vector[index] += sign * float(count)

    norm = math.sqrt(sum(value * value for value in vector))
    if norm > 0:
        vector = [value / norm for value in vector]

    return vector


def _embed_text_with_sentence_transformer(text: str) -> list[float]:
    """Create an embedding via the configured local BGE-M3 model."""
    model = _get_sentence_embedding_model()
    vector = model.encode([text], return_dense=True)["dense_vecs"][0]
    return [float(value) for value in vector]


def embed_texts_locally(texts: Sequence[str], dimensions: int = HASH_EMBED_DIM) -> list[list[float]]:
    """Embed texts using the configured local Chroma embedding mode."""
    if get_chroma_embedding_mode() == "bge":
        model = _get_sentence_embedding_model()
        device = str(next(model.model.parameters()).device)
        logger.info(f"[EMBED] model device: {device}")
        log_runtime_event(
            "local_embeddings",
            "embed_texts",
            "gpu_cuda" if device.startswith("cuda") else "cpu_only",
            {
                "mode": "bge",
                "text_count": len(texts),
                "device": device,
            },
        )
        vectors = model.encode(list(texts), return_dense=True)["dense_vecs"]
        return [[float(value) for value in row] for row in vectors]

    log_runtime_event(
        "local_embeddings",
        "embed_texts",
        "cpu_only",
        {
            "mode": "hash",
            "text_count": len(texts),
            "dimensions": dimensions,
        },
    )
    return [embed_text_locally(text, dimensions=dimensions) for text in texts]
