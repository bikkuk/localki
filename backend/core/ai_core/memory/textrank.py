from __future__ import annotations
import re
import numpy as np


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r'(?<=[.!?])\s+', text.strip())
    return [s.strip() for s in parts if len(s.strip()) > 30]


def _bag_of_words(sentence: str, vocab_idx: dict[str, int]) -> np.ndarray:
    vec = np.zeros(len(vocab_idx))
    for token in re.findall(r'\b\w+\b', sentence.lower()):
        if token in vocab_idx:
            vec[vocab_idx[token]] += 1
    return vec


def build_textrank_summary(text: str, num_sentences: int = 8) -> str:
    sentences = _split_sentences(text)
    if len(sentences) <= num_sentences:
        return text

    all_tokens = list({t for s in sentences for t in re.findall(r'\b\w+\b', s.lower())})
    vocab_idx = {t: i for i, t in enumerate(all_tokens)}

    vectors = np.array([_bag_of_words(s, vocab_idx) for s in sentences], dtype=float)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    vectors /= norms

    sim = vectors @ vectors.T
    np.fill_diagonal(sim, 0.0)

    n = len(sentences)
    scores = np.ones(n) / n
    damping = 0.85
    for _ in range(30):
        row_sums = sim.sum(axis=1)
        row_sums[row_sums == 0] = 1.0
        trans = sim / row_sums[:, None]
        scores = (1 - damping) / n + damping * (trans.T @ scores)

    top_indices = sorted(np.argsort(scores)[-num_sentences:])
    return " ".join(sentences[i] for i in top_indices)
