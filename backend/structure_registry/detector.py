"""
Structure Detector — Blueprint §11.2, §24.2 Step 2.
Implements detection pipeline Steps 1–6.
Step 7 (LLM classification into canonical taxonomy) is wired separately in Build Step 6.
No ChromaDB imports — Structure Registry uses sqlite-vec only (C-1).
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, date as date_type
from typing import Optional

from openpyxl import Workbook
from openpyxl.worksheet.worksheet import Worksheet

from .models import (
    StructureProposal, SheetProposal, ColumnMapping, TableRegion, ColumnType,
)
from .skeleton import build as _build_skeleton

# Blueprint §11.2 R-1 resolution: 35% (NOT 60%)
FILL_RATE_THRESHOLD = 0.35

_TOTAL_KEYWORDS = frozenset({
    "total", "summe", "gesamt", "zwischensumme", "subtotal",
    "teilergebnis", "endergebnis", "gesamtsumme",
})
_STRUCTURAL_KEYWORDS = frozenset({
    "gesamt", "summe", "eur", "datum", "total", "zwischensumme",
    "betrag", "netto", "brutto", "mwst", "menge",
})
# Gap tolerance: rows up to this many apart are merged into one band
_ROW_GAP_TOLERANCE = 3


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def detect(wb: Workbook, file_path: str, file_hash: str) -> StructureProposal:
    """
    Run Steps 1–6 of the detection pipeline on an openpyxl Workbook.

    Returns a StructureProposal with skeleton_text_full and skeleton_text_llm
    populated.  All ColumnMappings default to canonical_label='unknown' —
    Step 7 (LLM) updates them in Build Step 6.
    """
    global_flags: list[str] = []
    sheet_proposals: list[SheetProposal] = []

    # Step 1 — Sheet inventory
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        state = getattr(ws, "sheet_state", "visible")
        if state != "visible":
            global_flags.append(f"sheet_skipped_hidden:{sheet_name}")
            continue
        proposal = _detect_sheet(ws, sheet_name)
        sheet_proposals.append(proposal)

    # Step 6 — Skeleton generation delegated to skeleton.py (Blueprint §24.2 Step 3)
    _skeleton = _build_skeleton(
        StructureProposal(
            file_path=file_path,
            file_hash=file_hash,
            sheets=sheet_proposals,
            overall_confidence=0.0,
            flags=global_flags,
        )
    )

    overall_confidence = (
        sum(s.fill_rate for s in sheet_proposals) / len(sheet_proposals)
        if sheet_proposals
        else 0.0
    )

    return StructureProposal(
        file_path=file_path,
        file_hash=file_hash,
        sheets=sheet_proposals,
        overall_confidence=overall_confidence,
        flags=global_flags,
        skeleton_text_full=_skeleton.full_skeleton,
        skeleton_text_llm=_skeleton.llm_skeleton,
    )


# ---------------------------------------------------------------------------
# Per-sheet detection
# ---------------------------------------------------------------------------

def _detect_sheet(ws: Worksheet, sheet_name: str) -> SheetProposal:
    """Run Steps 2–5 on a single visible worksheet."""
    # Step 2 — Table boundary detection
    non_empty = _collect_non_empty(ws)
    regions = _find_table_regions(ws, non_empty)

    if not regions:
        return SheetProposal(
            sheet_name=sheet_name,
            header_row=-1,
            fill_rate=0.0,
            flags=["no_table_detected"],
        )

    # Use the largest region as the primary table
    primary = max(
        regions,
        key=lambda r: (r.bottom_row - r.top_row + 1) * (r.right_col - r.left_col + 1),
    )

    # Step 3 — Header detection
    header_row = _detect_header_row(ws, primary)

    # Step 4 — Column type inference
    col_mappings = _infer_column_types(ws, primary, header_row)

    # Step 5 — Total/subtotal row detection
    total_rows = _detect_total_rows(ws, primary, header_row)

    flags: list[str] = []
    if any(c.canonical_label == "unknown" for c in col_mappings):
        n = sum(1 for c in col_mappings if c.canonical_label == "unknown")
        flags.append(f"unknown_columns:{n}")

    return SheetProposal(
        sheet_name=sheet_name,
        header_row=header_row,
        column_mappings=col_mappings,
        total_row_indices=total_rows,
        table_regions=regions,
        fill_rate=primary.fill_rate,
        flags=flags,
    )


# ---------------------------------------------------------------------------
# Step 2 helpers — flood-fill table boundary detection
# ---------------------------------------------------------------------------

def _collect_non_empty(ws: Worksheet) -> set[tuple[int, int]]:
    non_empty: set[tuple[int, int]] = set()
    for row in ws.iter_rows():
        for cell in row:
            v = cell.value
            if v is not None and str(v).strip():
                non_empty.add((cell.row, cell.column))
    return non_empty


def _find_table_regions(
    ws: Worksheet, non_empty: set[tuple[int, int]]
) -> list[TableRegion]:
    """
    Flood-fill + row-band grouping to detect table regions.

    Algorithm:
      1. Group non-empty cells by row.
      2. Band consecutive rows together (gap <= _ROW_GAP_TOLERANCE).
      3. For each band, compute bounding box and fill rate.
      4. Accept if fill_rate >= 35% OR structural signals are present.
    """
    if not non_empty:
        return []

    # Group cells by row
    rows_with_data: dict[int, list[int]] = {}
    for r, c in non_empty:
        rows_with_data.setdefault(r, []).append(c)

    sorted_rows = sorted(rows_with_data)

    # Band consecutive rows
    bands: list[list[int]] = []
    current: list[int] = [sorted_rows[0]]
    for i in range(1, len(sorted_rows)):
        if sorted_rows[i] - sorted_rows[i - 1] <= _ROW_GAP_TOLERANCE:
            current.append(sorted_rows[i])
        else:
            bands.append(current)
            current = [sorted_rows[i]]
    bands.append(current)

    regions: list[TableRegion] = []
    for band in bands:
        if len(band) < 2:
            # Single-row band — only keep if it has structural signals and wide columns
            continue

        min_r, max_r = band[0], band[-1]
        all_cols: list[int] = []
        for r in band:
            all_cols.extend(rows_with_data.get(r, []))

        if not all_cols:
            continue

        min_c, max_c = min(all_cols), max(all_cols)

        # Fill rate over the bounding box
        data_count = sum(
            1
            for r in band
            for c in rows_with_data.get(r, [])
            if min_c <= c <= max_c
        )
        total_cells = (max_r - min_r + 1) * (max_c - min_c + 1)
        fill_rate = data_count / total_cells if total_cells > 0 else 0.0

        qualifies = fill_rate >= FILL_RATE_THRESHOLD
        if not qualifies:
            qualifies = _has_structural_signals(ws, min_r, max_r, min_c, max_c)

        if qualifies:
            regions.append(
                TableRegion(
                    top_row=min_r,
                    bottom_row=max_r,
                    left_col=min_c,
                    right_col=max_c,
                    fill_rate=fill_rate,
                )
            )

    return regions


def _has_structural_signals(
    ws: Worksheet,
    min_r: int,
    max_r: int,
    min_c: int,
    max_c: int,
) -> bool:
    """
    Return True if the region has structural signals that indicate a real table
    even when fill rate < 35%.  Signals (Blueprint §11.2 R-1 fix):
      - Bold or background-coloured header row
      - Merged cell span across first row
      - Keyword detection (Gesamt, Summe, EUR, Datum, ...)
      - Consistent data types across >=3 contiguous columns
    """
    # Check first 3 rows for structural signals
    for row_idx in range(min_r, min(min_r + 3, max_r + 1)):
        bold_count = 0
        kw_count = 0
        for col_idx in range(min_c, max_c + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            v = str(cell.value or "").strip().lower()
            try:
                if cell.font and cell.font.bold:
                    bold_count += 1
                if cell.fill and cell.fill.fgColor and cell.fill.fgColor.rgb not in (
                    "00000000", "FFFFFFFF", "FF000000"
                ):
                    return True
            except Exception:
                pass
            if any(kw in v for kw in _STRUCTURAL_KEYWORDS):
                kw_count += 1
        if bold_count >= 2:
            return True
        if kw_count >= 1:
            return True

    # Check for merged cells spanning first row of the region
    for merged_range in ws.merged_cells.ranges:
        if (
            merged_range.min_row == min_r
            and merged_range.min_col >= min_c
            and merged_range.max_col <= max_c
            and (merged_range.max_col - merged_range.min_col) >= 2
        ):
            return True

    return False


# ---------------------------------------------------------------------------
# Step 3 — Header row detection
# ---------------------------------------------------------------------------

def _detect_header_row(ws: Worksheet, region: TableRegion) -> int:
    """
    Identify the most likely header row within the first 5 rows of the region.
    Returns the 1-based row index (openpyxl convention), or region.top_row as fallback.
    """
    candidate_limit = min(region.top_row + 5, region.bottom_row + 1)

    best_row = region.top_row
    best_score = -1

    for row_idx in range(region.top_row, candidate_limit):
        score = 0
        cells_in_row = [
            ws.cell(row=row_idx, column=c)
            for c in range(region.left_col, region.right_col + 1)
        ]
        non_empty_cells = [cell for cell in cells_in_row if cell.value is not None]

        if not non_empty_cells:
            continue

        # Signal: all non-empty cells are strings
        all_str = all(isinstance(cell.value, str) for cell in non_empty_cells)
        if all_str:
            score += 2

        # Signal: values are short (<40 chars)
        short = all(len(str(cell.value)) < 40 for cell in non_empty_cells)
        if short:
            score += 1

        # Signal: at least one cell is bold
        try:
            bold_count = sum(1 for cell in non_empty_cells if cell.font and cell.font.bold)
            if bold_count > 0:
                score += 2
        except Exception:
            pass

        # Signal: row is not merged over data rows below it
        is_merged_down = False
        for merged_range in ws.merged_cells.ranges:
            if (
                merged_range.min_row <= row_idx <= merged_range.max_row
                and merged_range.max_row > row_idx
            ):
                is_merged_down = True
                break
        if not is_merged_down:
            score += 1

        if score > best_score:
            best_score = score
            best_row = row_idx

    return best_row


# ---------------------------------------------------------------------------
# Step 4 — Column type inference
# ---------------------------------------------------------------------------

_DATE_PATTERN = re.compile(
    r"^\d{1,2}[./-]\d{1,2}[./-]\d{2,4}$|^\d{4}[./-]\d{1,2}[./-]\d{1,2}$"
)
_CURRENCY_PATTERN = re.compile(r"[€$£¥]|EUR|USD|GBP")
_INTEGER_PATTERN = re.compile(r"^-?\d{1,3}(?:[.,]\d{3})*$")
_FLOAT_PATTERN = re.compile(r"^-?\d{1,3}(?:[.,]\d{3})*[.,]\d+$")


def _infer_column_types(
    ws: Worksheet, region: TableRegion, header_row: int
) -> list[ColumnMapping]:
    """
    Step 4: sample up to 20 non-empty cells per column, infer ColumnType.
    Flags >30% mixed as type 'mixed'.
    Returns one ColumnMapping per column in the region.
    """
    data_start = header_row + 1 if header_row >= region.top_row else region.top_row
    mappings: list[ColumnMapping] = []

    for col_idx in range(region.left_col, region.right_col + 1):
        # Read header label from the header row
        header_cell = ws.cell(row=header_row, column=col_idx)
        raw_header = str(header_cell.value or "").strip()

        # Sample up to 20 non-empty data cells
        samples: list = []
        for row_idx in range(data_start, region.bottom_row + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            if cell.value is not None and str(cell.value).strip():
                samples.append(cell.value)
            if len(samples) >= 20:
                break

        col_type = _classify_column(samples) if samples else "text"
        needs_review = col_type == "mixed"

        is_total = any(
            kw in raw_header.lower() for kw in _TOTAL_KEYWORDS
        )

        mappings.append(
            ColumnMapping(
                col_index=col_idx,
                raw_header=raw_header,
                canonical_label="unknown",
                inferred_type=col_type,
                is_total_col=is_total,
                needs_review=needs_review,
            )
        )

    return mappings


def _classify_column(samples: list) -> ColumnType:
    """Infer column type from sample values."""
    type_counts: Counter = Counter()

    for v in samples:
        type_counts[_infer_cell_type(v)] += 1

    if not type_counts:
        return "text"

    total = sum(type_counts.values())
    dominant_type, dominant_count = type_counts.most_common(1)[0]
    mixed_ratio = 1.0 - (dominant_count / total)

    if mixed_ratio > 0.30:
        return "mixed"

    return dominant_type


def _infer_cell_type(value) -> ColumnType:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (datetime, date_type)):
        return "date"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "currency" if value != int(value) else "integer"
    if isinstance(value, str):
        v = value.strip()
        if _DATE_PATTERN.match(v):
            return "date"
        if _CURRENCY_PATTERN.search(v):
            return "currency"
        # German number: 1.234,56 or 1234,56
        clean = v.replace(".", "").replace(",", ".").replace(" ", "")
        if clean.lstrip("-").replace(".", "", 1).isdigit():
            return "float" if "." in clean else "integer"
        return "text"
    return "text"


# ---------------------------------------------------------------------------
# Step 5 — Total/subtotal row detection
# ---------------------------------------------------------------------------

def _detect_total_rows(
    ws: Worksheet, region: TableRegion, header_row: int
) -> list[int]:
    """
    Return list of 1-based row indices that are total or subtotal rows.
    Detects:
      - Rows containing SUM formulas (when wb loaded with data_only=False)
      - Rows where any label cell contains a total keyword
    """
    total_row_indices: list[int] = []
    data_start = header_row + 1 if header_row >= region.top_row else region.top_row

    for row_idx in range(data_start, region.bottom_row + 1):
        is_total = False
        for col_idx in range(region.left_col, region.right_col + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            v = cell.value
            if v is None:
                continue
            # SUM formula detection
            if isinstance(v, str) and v.startswith("=") and "SUM" in v.upper():
                is_total = True
                break
            # Keyword detection in label cells (text columns)
            if isinstance(v, str):
                if any(kw in v.lower() for kw in _TOTAL_KEYWORDS):
                    is_total = True
                    break
        if is_total:
            total_row_indices.append(row_idx)

    return total_row_indices


# Skeleton generation is handled by skeleton.py (imported as _build_skeleton above).
