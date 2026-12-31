"""
Structure Matcher — Blueprint §11.3, §22.3 C-3, §22.8 G-4, §22.9 G-5, §24.2 Step 5.

Composite match score = 0.5 × cosine_sim
                      + 0.2 × col_count_match
                      + 0.1 × sheet_count_match
                      + 0.2 × header_jaccard

Thresholds (§11.3):
  >= 0.88  auto-apply   (C-3: non-blocking toast required in UI — was_auto_matched=True)
  0.65–0.87  confirm UI  (was_auto_matched=False)
  < 0.65   treat as new  (matched=False)

No ChromaDB — ADR-REGISTRY-001.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from core.ai_core.memory.embeddings import OllamaEmbeddingClient
from .models import MatchResult, StructureProposal, StructureTemplate
from . import registry as _reg

logger = logging.getLogger(__name__)

# Composite score weights (Blueprint §11.3)
_W_COSINE = 0.5
_W_COL_COUNT = 0.2
_W_SHEET_COUNT = 0.1
_W_HEADER_JACCARD = 0.2

# Threshold boundaries
_THRESHOLD_AUTO = 0.88   # auto-apply + toast notification (C-3)
_THRESHOLD_CONFIRM = 0.65  # show pre-filled confirm UI

# How many vector candidates to fetch before re-scoring with structural signals
_CANDIDATE_K = 5


class StructureMatcher:
    """
    Embeds a StructureProposal skeleton, finds the nearest saved templates,
    scores them with a composite metric, and applies the Blueprint thresholds.

    Usage:
        matcher = StructureMatcher()   # endpoint/model from app settings (2.5)
        result  = matcher.match(proposal)
    """

    def __init__(
        self,
        ollama_base_url: str | None = None,
        ollama_embedding_model: str | None = None,
        db_path: Optional[Path] = None,
        candidate_k: int = _CANDIDATE_K,
    ) -> None:
        if ollama_base_url is None or ollama_embedding_model is None:
            from app.core.config import settings
            if ollama_base_url is None:
                ollama_base_url = settings.ollama_base_url
            if ollama_embedding_model is None:
                ollama_embedding_model = settings.ollama_embedding_model
        self._client = OllamaEmbeddingClient(
            base_url=ollama_base_url,
            model=ollama_embedding_model,
        )
        self._db_path = db_path
        self._candidate_k = candidate_k

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def match(
        self,
        proposal: StructureProposal,
        force_redetect: bool = False,
    ) -> MatchResult:
        """
        Attempt to match proposal against the registry.

        Returns MatchResult with:
          matched=True, score>=0.65  — use template (auto or confirm)
          matched=False              — treat as new unknown structure

        G-5: force_redetect=True bypasses the registry entirely.
        G-4: if embedding call fails (VRAM conflict), logs a warning and
             returns matched=False so the caller can queue and retry.
        """
        # G-5 — force re-detect: skip registry entirely
        if force_redetect:
            logger.info("force_redetect=True — skipping registry lookup")
            return MatchResult(matched=False, score=0.0, force_redetect=True)

        # Embed the LLM skeleton (G-4 VRAM guard)
        text = proposal.skeleton_text_llm.strip() or proposal.skeleton_text_full.strip()
        if not text:
            logger.warning("StructureMatcher: proposal has no skeleton text — returning no-match")
            return MatchResult(matched=False, score=0.0)

        try:
            embedding = self._client.embed_query(text)
        except Exception as exc:
            # G-4: VRAM conflict or Ollama unavailable — degrade gracefully
            logger.warning(
                "StructureMatcher: embedding call failed (%s) — "
                "VRAM conflict likely. Returning no-match; caller should retry.",
                exc,
            )
            return MatchResult(matched=False, score=0.0)

        # Query registry for top-k vector candidates
        candidates = _reg.find_similar(
            embedding,
            top_k=self._candidate_k,
            db_path=self._db_path,
        )
        if not candidates:
            return MatchResult(matched=False, score=0.0)

        # Score each candidate and keep the best
        best_id, best_score, best_template = None, -1.0, None
        for template_id, l2_distance in candidates:
            template = _reg.get_template(template_id, db_path=self._db_path)
            if template is None:
                continue
            score = _composite_score(proposal, template, l2_distance)
            if score > best_score:
                best_id, best_score, best_template = template_id, score, template

        if best_template is None or best_score < _THRESHOLD_CONFIRM:
            return MatchResult(matched=False, score=max(0.0, best_score))

        auto = best_score >= _THRESHOLD_AUTO
        return MatchResult(
            matched=True,
            score=best_score,
            template_id=best_id,
            template=best_template,
            was_auto_matched=auto,
        )


# ---------------------------------------------------------------------------
# Convenience module-level function
# ---------------------------------------------------------------------------

def match(
    proposal: StructureProposal,
    ollama_base_url: str | None = None,
    ollama_embedding_model: str | None = None,
    db_path: Optional[Path] = None,
    force_redetect: bool = False,
) -> MatchResult:
    """
    Stateless one-shot wrapper around StructureMatcher.match().
    Creates a fresh embedding client per call — prefer StructureMatcher()
    when matching multiple proposals in a session. Endpoint/model default
    to app settings (trust repair 2.5).
    """
    return StructureMatcher(
        ollama_base_url=ollama_base_url,
        ollama_embedding_model=ollama_embedding_model,
        db_path=db_path,
    ).match(proposal, force_redetect=force_redetect)


# ---------------------------------------------------------------------------
# Composite scoring — Blueprint §11.3
# ---------------------------------------------------------------------------

def _composite_score(
    proposal: StructureProposal,
    template: StructureTemplate,
    l2_distance: float,
) -> float:
    """
    composite = 0.5 × cosine_sim
              + 0.2 × col_count_match
              + 0.1 × sheet_count_match
              + 0.2 × header_jaccard

    cosine_sim derived from L2 distance on L2-normalised nomic-embed-text
    vectors: cosine_sim = 1 - dist² / 2, clamped to [0, 1].
    """
    cosine_sim = _l2_to_cosine(l2_distance)
    col_match = _col_count_score(proposal, template)
    sheet_match = _sheet_count_score(proposal, template)
    jaccard = _header_jaccard(proposal, template)

    return (
        _W_COSINE * cosine_sim
        + _W_COL_COUNT * col_match
        + _W_SHEET_COUNT * sheet_match
        + _W_HEADER_JACCARD * jaccard
    )


def _l2_to_cosine(l2_distance: float) -> float:
    """
    Convert L2 distance to cosine similarity for L2-normalised vectors.
    cosine_sim = 1 - L2² / 2.  Clamped to [0, 1].
    """
    return max(0.0, min(1.0, 1.0 - (l2_distance ** 2) / 2.0))


def _col_count_score(proposal: StructureProposal, template: StructureTemplate) -> float:
    """1.0 when column counts match exactly; decreases proportionally."""
    p_cols = sum(len(sp.column_mappings) for sp in proposal.sheets)
    t_cols = sum(len(st.column_mappings) for st in template.sheet_templates)
    denom = max(p_cols, t_cols, 1)
    return 1.0 - abs(p_cols - t_cols) / denom


def _sheet_count_score(proposal: StructureProposal, template: StructureTemplate) -> float:
    """1.0 when sheet counts match; decreases proportionally."""
    p_sheets = len(proposal.sheets)
    t_sheets = len(template.sheet_templates)
    denom = max(p_sheets, t_sheets, 1)
    return 1.0 - abs(p_sheets - t_sheets) / denom


def _header_jaccard(proposal: StructureProposal, template: StructureTemplate) -> float:
    """
    Jaccard similarity over the normalised raw_header label sets.
    Returns 0.0 when either set is empty (no headers detected).
    """
    p_headers: set[str] = {
        cm.raw_header.lower().strip()
        for sp in proposal.sheets
        for cm in sp.column_mappings
        if cm.raw_header.strip()
    }
    t_headers: set[str] = {
        cm.raw_header.lower().strip()
        for st in template.sheet_templates
        for cm in st.column_mappings
        if cm.raw_header.strip()
    }
    union = p_headers | t_headers
    if not union:
        return 0.0
    return len(p_headers & t_headers) / len(union)
