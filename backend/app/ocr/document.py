"""One file in, one OcrPage per page out.

Reading order is region-major (top to bottom, then left to right within a
band) and word-major inside a region, because a Beleg's totals block sits to
the right of its table and a naive top-to-bottom word sort interleaves them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from app.ocr import layout, render
from app.ocr import tables as tables_module
from app.ocr.engine import OcrWord, read_words

logger = logging.getLogger(__name__)


@dataclass
class OcrPage:
    page_no: int
    width: int
    height: int
    text: str
    words: list[OcrWord] = field(default_factory=list)
    regions: list[layout.Region] = field(default_factory=list)
    tables: list = field(default_factory=list)
    mean_confidence: float = 0.0


def read_document(path: Path) -> list[OcrPage]:
    pages: list[OcrPage] = []
    for index, image in enumerate(render.render_pages(Path(path)), start=1):
        pages.append(read_page(image, index))
    return pages


def read_page(image, page_no: int) -> OcrPage:
    words = read_words(image)
    regions = layout.regions(image)
    kept_regions = [r for r in regions if r.kind not in layout.GARBAGE_KINDS]
    buckets = layout.assign(words, regions)

    page_tables = []
    table_text: dict[int, str] = {}
    for index, region in enumerate(regions):
        if region.kind != "table" or region.kind in layout.GARBAGE_KINDS:
            continue
        table = tables_module.read_table(image, region, words)
        if table is not None:
            page_tables.append(table)
            table_text[index] = table.as_text()

    kept_words: list[OcrWord] = []
    ordered_chunks: list[tuple[float, float, str]] = []
    for index, region in enumerate(regions):
        if region.kind in layout.GARBAGE_KINDS:
            continue
        region_words = buckets.get(index, [])
        if not region_words:
            continue
        kept_words.extend(region_words)
        # A reconstructed grid indexes far better than the region's words in
        # reading order: rows stay rows instead of interleaving across columns.
        ordered_chunks.append(
            (region.y0, region.x0, table_text.get(index) or _as_text(region_words))
        )

    loose = buckets.get(-1, [])
    kept_words.extend(loose)
    for word in loose:
        ordered_chunks.append((word.y0, word.x0, word.text))

    ordered_chunks.sort(key=lambda item: (round(item[0] / 40.0), item[1]))
    text = "\n".join(chunk for _, _, chunk in ordered_chunks if chunk.strip())

    confidence = (
        sum(word.conf for word in kept_words) / len(kept_words) if kept_words else 0.0
    )

    return OcrPage(
        page_no=page_no,
        width=image.width,
        height=image.height,
        text=text,
        words=kept_words,
        regions=kept_regions,
        tables=page_tables,
        mean_confidence=confidence,
    )


def _as_text(words: list[OcrWord]) -> str:
    lines: dict[int, list[OcrWord]] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)
    rendered = []
    for _, line_words in sorted(lines.items(), key=lambda item: min(w.y0 for w in item[1])):
        rendered.append(" ".join(w.text for w in sorted(line_words, key=lambda w: w.x0)))
    return "\n".join(rendered)
