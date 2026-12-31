"""Where things are on the page, and which of them are worth keeping.

The layout head emits overlapping candidates for the same area (a heading is
routinely proposed as title, text and reference at once). Upstream resolves
this while tagging OCR boxes; we do not use that path, so we resolve it here:
highest score wins an area, and page furniture is dropped.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.ocr import models
from app.ocr.engine import OcrWord

# Headers and footers repeat on every page; indexing them buries real content
# under boilerplate. 'reference' is what the head calls a footer line.
GARBAGE_KINDS = frozenset({"reference"})

# Above this share of the smaller box, two candidates describe the same area.
_SAME_AREA = 0.5


@dataclass(frozen=True)
class Region:
    kind: str
    x0: float
    y0: float
    x1: float
    y1: float
    score: float

    @property
    def area(self) -> float:
        return max(0.0, self.x1 - self.x0) * max(0.0, self.y1 - self.y0)

    def contains(self, word: OcrWord) -> bool:
        return self.x0 <= word.cx <= self.x1 and self.y0 <= word.cy <= self.y1


def regions(image) -> list[Region]:
    raw = models.layout_model()([image])[0]
    candidates = [
        Region(
            kind=item["type"],
            x0=item["bbox"][0],
            y0=item["bbox"][1],
            x1=item["bbox"][2],
            y1=item["bbox"][3],
            score=item["score"],
        )
        for item in raw
    ]
    return _resolve_overlaps(candidates)


def _resolve_overlaps(candidates: list[Region]) -> list[Region]:
    kept: list[Region] = []
    for region in sorted(candidates, key=lambda r: r.score, reverse=True):
        if region.area <= 0:
            continue
        if any(_same_area(region, other) for other in kept):
            continue
        kept.append(region)
    return sorted(kept, key=lambda r: (r.y0, r.x0))


def _same_area(a: Region, b: Region) -> bool:
    overlap_x = min(a.x1, b.x1) - max(a.x0, b.x0)
    overlap_y = min(a.y1, b.y1) - max(a.y0, b.y0)
    if overlap_x <= 0 or overlap_y <= 0:
        return False
    smaller = min(a.area, b.area)
    return smaller > 0 and (overlap_x * overlap_y) / smaller >= _SAME_AREA


def assign(words: list[OcrWord], region_list: list[Region]) -> dict[int, list[OcrWord]]:
    """Each word joins the smallest region containing its centre, or -1."""
    buckets: dict[int, list[OcrWord]] = {-1: []}
    for index in range(len(region_list)):
        buckets[index] = []
    for word in words:
        best_index, best_area = -1, None
        for index, region in enumerate(region_list):
            if region.contains(word) and (best_area is None or region.area < best_area):
                best_index, best_area = index, region.area
        buckets[best_index].append(word)
    return buckets
