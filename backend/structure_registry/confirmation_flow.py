"""
Confirmation flow orchestrator — Blueprint §22.3 C-3, §22.6 G-2, §22.9 G-5, §24.2 Step 7.

run_confirmation_flow() sits between detection/labeling and the UI confirmation step.
It decides which of the three actions applies, updates registry stats for auto-applied
matches, and collects the needs_review_columns list for the UI to highlight.

Saving new templates happens AFTER the user confirms via the API endpoint
(POST /api/structure-registry/confirm), not here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

from .matcher import StructureMatcher
from .models import StructureProposal, StructureTemplate, SheetTemplate
from . import registry as _reg

# Action vocabulary returned to the UI layer
Action = Literal["auto_applied", "needs_confirmation", "new_template"]


# ---------------------------------------------------------------------------
# ConfirmationResult — returned to caller / serialised to API response
# ---------------------------------------------------------------------------

@dataclass
class ConfirmationResult:
    """
    Output of run_confirmation_flow().

    action values:
      auto_applied      — score >= 0.88, template applied silently + C-3 toast triggered
      needs_confirmation — score 0.65–0.87, user must review the pre-filled UI
      new_template      — score < 0.65 or no match, full detection shown for confirmation

    needs_review_columns — list of {"sheet", "col_index", "header"} dicts for every
                           column whose canonical_label is still 'unknown' (Blueprint §24.2
                           Step 7d — UI must highlight these with a warning indicator).
    """
    action: Action
    proposal: StructureProposal
    template_id: Optional[str]
    match_score: float
    needs_review_columns: list[dict] = field(default_factory=list)
    force_redetect: bool = False
    was_auto_matched: bool = False
    matched_template: Optional[StructureTemplate] = None


# ---------------------------------------------------------------------------
# Orchestration entry point
# ---------------------------------------------------------------------------

def run_confirmation_flow(
    proposal: StructureProposal,
    matcher: StructureMatcher,
    force_redetect: bool = False,
    db_path: Optional[Path] = None,
) -> ConfirmationResult:
    """
    Orchestrate: match → decide action → update stats (auto only) → return result.

    G-5: force_redetect=True is forwarded to matcher.match() which bypasses registry.
    G-4: embedding failure inside matcher returns matched=False; treated as new_template.
    C-3: auto_applied updates registry stats immediately; UI layer must show toast.
    """
    match_result = matcher.match(proposal, force_redetect=force_redetect)

    # Collect columns the LLM could not classify (UI must highlight these)
    needs_review = [
        {
            "sheet": sp.sheet_name,
            "col_index": cm.col_index,
            "header": cm.raw_header,
        }
        for sp in proposal.sheets
        for cm in sp.column_mappings
        if cm.canonical_label == "unknown"
    ]

    if match_result.was_auto_matched:
        # C-3: auto-apply — update stats NOW; UI shows non-blocking toast
        _reg.update_template_stats(
            match_result.template_id,
            match_result.score,
            was_auto_matched=True,
            db_path=db_path,
        )
        _reg.map_file_to_template(
            proposal.file_hash,
            match_result.template_id,
            match_result.score,
            was_auto_matched=True,
            db_path=db_path,
        )
        return ConfirmationResult(
            action="auto_applied",
            proposal=proposal,
            template_id=match_result.template_id,
            match_score=match_result.score,
            needs_review_columns=needs_review,
            force_redetect=force_redetect,
            was_auto_matched=True,
            matched_template=match_result.template,
        )

    if match_result.matched:
        # Score 0.65–0.87 — show pre-filled confirmation UI; do NOT update stats yet
        return ConfirmationResult(
            action="needs_confirmation",
            proposal=proposal,
            template_id=match_result.template_id,
            match_score=match_result.score,
            needs_review_columns=needs_review,
            force_redetect=force_redetect,
            was_auto_matched=False,
            matched_template=match_result.template,
        )

    # No match — score < 0.65, VRAM failure, empty registry, or force_redetect
    return ConfirmationResult(
        action="new_template",
        proposal=proposal,
        template_id=None,
        match_score=match_result.score,
        needs_review_columns=needs_review,
        force_redetect=match_result.force_redetect or force_redetect,
        was_auto_matched=False,
        matched_template=None,
    )


# ---------------------------------------------------------------------------
# Helper: build a StructureTemplate from a confirmed StructureProposal
# ---------------------------------------------------------------------------

def proposal_to_template(
    proposal: StructureProposal,
    confidence: float = 0.0,
    source_hint: Optional[str] = None,
) -> StructureTemplate:
    """
    Convert a user-confirmed StructureProposal into a StructureTemplate
    ready for persistence.  Called by the /confirm endpoint on new_template saves.
    """
    return StructureTemplate(
        sheet_templates=[
            SheetTemplate(
                sheet_name_pattern=sp.sheet_name,
                header_row=sp.header_row,
                column_mappings=sp.column_mappings,
                total_row_indices=sp.total_row_indices,
                table_regions=sp.table_regions,
            )
            for sp in proposal.sheets
        ],
        confidence_on_creation=confidence,
        skeleton_text_full=proposal.skeleton_text_full,
        skeleton_text_llm=proposal.skeleton_text_llm,
        source_hint=source_hint,
    )
