"""
Skeleton text generation for the Structure Registry.
Blueprint §11.2 Step 6, §22.4 C-4, §24.2 Step 3.

Public API: build(proposal) -> SkeletonResult
detector.py delegates here — do not re-implement this logic there.
"""
from __future__ import annotations

from dataclasses import dataclass

from .models import StructureProposal, SheetProposal

# Blueprint §22.4 C-4: cap on the LLM-bound skeleton slice only.
# Full skeleton is stored uncapped in SQLite for display and embedding.
LLM_SKELETON_CAP = 3_500

# Sheets below this fill rate are deprioritised in the LLM slice and dropped first
# when the cap is reached (Blueprint §22.4 C-4: "drop low-fill sheets").
_LOW_FILL_THRESHOLD = 0.35


# ---------------------------------------------------------------------------
# Public result type
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SkeletonResult:
    full_skeleton: str   # uncapped — for SQLite storage and display
    llm_skeleton: str    # capped at LLM_SKELETON_CAP — for embedding and LLM calls


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def build(proposal: StructureProposal) -> SkeletonResult:
    """
    Generate full and LLM-capped skeleton text from a StructureProposal.

    Full skeleton:
      - All visible sheets, sorted by column density (most columns first).
      - No character limit.

    LLM skeleton (section-preserving truncation per Blueprint §22.4 C-4):
      - High-fill sheets (fill_rate >= 35%) are included first, ordered by column
        density.
      - Low-fill sheets are appended after high-fill; they are dropped first when
        the cap is reached.
      - Skipped sheets are listed in a trailing FLAGS line as
        "<name> — unlabeled — pending review".
      - Total length <= LLM_SKELETON_CAP characters.
    """
    sheets = proposal.sheets

    # ── Full skeleton: all sheets by column density
    all_sorted = sorted(sheets, key=lambda s: len(s.column_mappings), reverse=True)
    full_parts = [_render_sheet(s) for s in all_sorted]
    full = "\n\n".join(full_parts).strip()

    # ── LLM skeleton: high-fill first, low-fill last, drop low-fill if cap exceeded
    high_fill = sorted(
        (s for s in sheets if s.fill_rate >= _LOW_FILL_THRESHOLD),
        key=lambda s: len(s.column_mappings),
        reverse=True,
    )
    low_fill = sorted(
        (s for s in sheets if s.fill_rate < _LOW_FILL_THRESHOLD),
        key=lambda s: len(s.column_mappings),
        reverse=True,
    )
    ordered = high_fill + low_fill

    llm_parts: list[str] = []
    skipped: list[str] = []
    remaining = LLM_SKELETON_CAP

    for sp in ordered:
        section = _render_sheet(sp)
        # Account for the "\n\n" separator between sections
        cost = len(section) + (2 if llm_parts else 0)
        if cost <= remaining:
            llm_parts.append(section)
            remaining -= cost
        else:
            skipped.append(sp.sheet_name)

    if skipped:
        flag_line = "FLAGS: " + "; ".join(
            f"{name} — unlabeled — pending review" for name in skipped
        )
        separator_cost = 2 if llm_parts else 0
        if len(flag_line) + separator_cost <= remaining:
            llm_parts.append(flag_line)
        elif remaining > separator_cost:
            # Append a truncated flags line rather than omitting skipped sheets entirely
            llm_parts.append(flag_line[: remaining - separator_cost])

    llm = "\n\n".join(llm_parts).strip()

    return SkeletonResult(full_skeleton=full, llm_skeleton=llm)


# ---------------------------------------------------------------------------
# Sheet renderer — shared by full and LLM paths
# ---------------------------------------------------------------------------

def _render_sheet(sp: SheetProposal) -> str:
    """
    Render one SheetProposal as a compact, human-readable skeleton block.
    The same format is used for both full and LLM slices; the LLM path
    controls which sheets are included, not how they are rendered.
    """
    lines: list[str] = [f"SHEET: {sp.sheet_name}"]
    lines.append(f"  fill_rate={sp.fill_rate:.2f}  header_row={sp.header_row}")

    if sp.flags:
        lines.append(f"  flags={','.join(sp.flags)}")

    if sp.column_mappings:
        lines.append("  COLUMNS:")
        for cm in sp.column_mappings:
            label_tag = f"[{cm.canonical_label}]" if cm.canonical_label != "unknown" else "[?]"
            suffixes = ""
            if cm.is_total_col:
                suffixes += " TOTAL"
            if cm.needs_review:
                suffixes += " REVIEW"
            lines.append(
                f"    col{cm.col_index:02d} {label_tag}"
                f" {cm.raw_header!r} type={cm.inferred_type}{suffixes}"
            )

    if sp.total_row_indices:
        lines.append(f"  total_rows={sp.total_row_indices}")

    if sp.table_regions:
        lines.append(f"  table_regions={len(sp.table_regions)}")

    return "\n".join(lines)
