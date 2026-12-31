"""Rows x columns -> cells, and a word in each.

Upstream's construct_table is deliberately not used: it pulls in a Chinese
tokenizer and emits RAGFlow-shaped HTML (spec §3, D2's consequence). The
geometry is all we take; the assignment below is ours and debuggable in German.

**Rows come from the model, columns do not.** Measured 2026-07-31 on the
fixture: the TSR head returns clean, well-separated row bands, but for a
four-column table it proposes FIVE column boxes that overlap each other by
~30 px — it is guessing a roughly even split rather than finding the gutters.
Columns are therefore derived from the words themselves: merge every word
interval on the x-axis and cut where a gap is wider than a line is tall. That
is robust by construction, because a gutter only survives if it is empty in
EVERY row — one word spanning it and the split does not happen.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from app.ocr import models
from app.ocr.engine import OcrWord
from app.ocr.layout import Region

logger = logging.getLogger(__name__)

_PAD = 8            # px of margin around the region, so edge glyphs are not clipped
_MIN_SPAN = 4.0     # px; a row band thinner than this is head noise
_GUTTER_FACTOR = 1.2  # a column gutter is wider than 1.2x the height of a line


@dataclass
class OcrTable:
    region: Region
    n_rows: int
    n_cols: int
    cells: list[list[str]] = field(default_factory=list)
    cell_boxes: list[list[tuple[float, float, float, float]]] = field(default_factory=list)
    header_row: int = -1

    def as_text(self) -> str:
        return "\n".join(" | ".join(row) for row in self.cells)


def read_table(image, region: Region, words: list[OcrWord]) -> OcrTable | None:
    left = max(0, int(region.x0) - _PAD)
    top = max(0, int(region.y0) - _PAD)
    right = min(image.width, int(region.x1) + _PAD)
    bottom = min(image.height, int(region.y1) + _PAD)
    if right - left < 2 or bottom - top < 2:
        return None

    inside = [
        w for w in words
        if left <= w.cx <= right and top <= w.cy <= bottom
    ]
    if not inside:
        return None

    crop = image.crop((left, top, right, bottom))
    structure = models.table_model()([crop], thr=0.2)[0]
    if not structure:
        return None

    # Rows from the model (accurate), put back into page coordinates.
    rows = _spans(structure, ("table row", "table column header", "table projected row header"),
                  axis="y")
    rows = [(a + top, b + top) for a, b in rows]
    if not rows:
        rows = _line_bands(inside)
    # Columns from the words (see the module docstring for why).
    cols = _gutter_columns(inside)
    if not rows or not cols:
        return None

    cells = [["" for _ in cols] for _ in rows]
    boxes = [
        [(cols[c][0], rows[r][0], cols[c][1], rows[r][1]) for c in range(len(cols))]
        for r in range(len(rows))
    ]
    for word in words:
        r = _index_of(word.cy, rows)
        c = _index_of(word.cx, cols)
        if r is None or c is None:
            continue
        cells[r][c] = f"{cells[r][c]} {word.text}".strip()

    header_row = 0 if any(b["label"] == "table column header" for b in structure) else -1
    return OcrTable(
        region=region,
        n_rows=len(rows),
        n_cols=len(cols),
        cells=cells,
        cell_boxes=boxes,
        header_row=header_row,
    )


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if not ordered:
        return 0.0
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _gutter_columns(words: list[OcrWord]) -> list[tuple[float, float]]:
    """Merge word intervals on x; every surviving gap is a column gutter."""
    line_height = _median([w.y1 - w.y0 for w in words])
    threshold = max(6.0, line_height * _GUTTER_FACTOR)
    intervals = sorted((w.x0, w.x1) for w in words)
    merged: list[list[float]] = [list(intervals[0])]
    for x0, x1 in intervals[1:]:
        if x0 - merged[-1][1] <= threshold:
            merged[-1][1] = max(merged[-1][1], x1)
        else:
            merged.append([x0, x1])
    # Widen each column to the midpoint of its gutters, so a word that sits
    # slightly outside its cluster still lands in the right cell.
    columns: list[tuple[float, float]] = []
    for index, (x0, x1) in enumerate(merged):
        low = x0 if index == 0 else (merged[index - 1][1] + x0) / 2.0
        high = x1 if index == len(merged) - 1 else (x1 + merged[index + 1][0]) / 2.0
        columns.append((low, high))
    return columns


def _line_bands(words: list[OcrWord]) -> list[tuple[float, float]]:
    """Fallback rows: one band per Tesseract text line."""
    lines: dict[int, list[OcrWord]] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)
    bands = [
        (min(w.y0 for w in group), max(w.y1 for w in group))
        for group in lines.values()
    ]
    return sorted(bands)


def _spans(structure: list[dict], labels: tuple[str, ...], axis: str) -> list[tuple[float, float]]:
    lo_key, hi_key = ("top", "bottom") if axis == "y" else ("x0", "x1")
    raw = [
        (float(b[lo_key]), float(b[hi_key]))
        for b in structure
        if b["label"] in labels and float(b[hi_key]) - float(b[lo_key]) >= _MIN_SPAN
    ]
    if not raw:
        return []
    raw.sort()
    merged: list[tuple[float, float]] = [raw[0]]
    for lo, hi in raw[1:]:
        prev_lo, prev_hi = merged[-1]
        overlap = min(hi, prev_hi) - max(lo, prev_lo)
        shorter = min(hi - lo, prev_hi - prev_lo)
        if shorter > 0 and overlap / shorter > 0.5:      # the head duplicated a band
            merged[-1] = (min(lo, prev_lo), max(hi, prev_hi))
        else:
            merged.append((lo, hi))
    return merged


def _index_of(value: float, spans: list[tuple[float, float]]) -> int | None:
    for index, (lo, hi) in enumerate(spans):
        if lo <= value <= hi:
            return index
    return None
