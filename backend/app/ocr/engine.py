"""Tesseract's German model — the only thing in this app that reads characters.

Deliberately NOT DeepDoc's recognizer: its dictionary has no o-umlaut, no
eszett, no A/O-umlaut and no Euro sign, so a CTC decode over it cannot emit
them. Verified 2026-07-31 against the upstream dictionary (spec §2).

image_to_data rather than image_to_string: we need the box and the confidence
per word, which is exactly what ERKANNT promises the user.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass

from app.core.config import settings

logger = logging.getLogger(__name__)

_LANG = "deu"
_RECOVERY_MIN_CONF = 0.5
_configured = False


class TesseractMissingError(RuntimeError):
    """The Tesseract binary is not installed on this machine."""


@dataclass(frozen=True)
class OcrWord:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float          # 0.0 - 1.0
    line: int            # monotonic within a page; words sharing it share a text line

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2.0


# Where the UB-Mannheim installer puts it. Consulted only after PATH, and only
# because winget does not refresh the PATH of an already-running process —
# without this, OCR appears broken on a machine where it is correctly installed.
_WINDOWS_FALLBACKS = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)


def _resolve_cmd() -> str | None:
    """Configured path, then PATH, then the standard install location."""
    if settings.tesseract_cmd:
        return str(settings.tesseract_cmd)
    found = shutil.which("tesseract")
    if found:
        return found
    for candidate in _WINDOWS_FALLBACKS:
        if os.path.isfile(candidate):
            return candidate
    return None


def _configure() -> None:
    global _configured
    if _configured:
        return
    import pytesseract

    resolved = _resolve_cmd()
    if resolved:
        pytesseract.pytesseract.tesseract_cmd = resolved
    _configured = True


def _image_to_data(image, config: str = ""):
    """Seam so the missing-binary path is testable without uninstalling anything."""
    import pytesseract

    return pytesseract.image_to_data(
        image, lang=_LANG, config=config, output_type=pytesseract.Output.DICT
    )


def read_words(image) -> list[OcrWord]:
    """Read a page in two passes and merge, because one pass loses words.

    Measured 2026-07-31: on a scanned Beleg, the default page segmentation
    found the box of a header word sitting against a table border and returned
    it BLANK — a detected region with its characters thrown away, reported at
    confidence 95. Sparse-text mode (--psm 11) reads the same word correctly.

    A word that vanishes without a trace is the OCR form of the silent row
    truncation trust repair 2.1 removed, so the default pass supplies the
    reading order and the sparse pass fills its holes. Costs one extra
    Tesseract run per page (~0.4 s); losing a figure costs far more.
    """
    import pytesseract

    _configure()
    try:
        base = _image_to_data(image)
        sparse = _image_to_data(image, config="--psm 11")
    except pytesseract.TesseractNotFoundError as exc:
        raise TesseractMissingError(
            "Die Texterkennung ist auf diesem Rechner nicht einsatzbereit: "
            "Tesseract ist nicht installiert. Einmalig installieren mit "
            "„winget install UB-Mannheim.TesseractOCR“ (deutsche Sprachdatei "
            "ist enthalten)."
        ) from exc

    words = _as_words(base)
    for extra in _as_words(sparse, line_offset=len(words) + 1000):
        # The recovery pass also reads table borders and speckle as text. It
        # exists to rescue a real word the first pass dropped, and a real word
        # comes back confidently — the header word measured 0.96. Anything
        # weak here is noise the first pass was right to leave out.
        if extra.conf < _RECOVERY_MIN_CONF:
            continue
        if not any(_overlaps(extra, known) for known in words):
            words.append(_relined(extra, words))
    return sorted(words, key=lambda w: (w.line, w.x0))


def _as_words(data: dict, line_offset: int = 0) -> list[OcrWord]:
    words: list[OcrWord] = []
    line_ids: dict[tuple, int] = {}
    for index, raw_text in enumerate(data["text"]):
        text = (raw_text or "").strip()
        if not text:
            continue
        conf = float(data["conf"][index])
        if conf < 0:
            continue  # Tesseract's marker for a structural box, not a word
        key = (data["block_num"][index], data["par_num"][index], data["line_num"][index])
        line = line_ids.setdefault(key, len(line_ids)) + line_offset
        left, top = float(data["left"][index]), float(data["top"][index])
        words.append(
            OcrWord(
                text=text,
                x0=left,
                y0=top,
                x1=left + float(data["width"][index]),
                y1=top + float(data["height"][index]),
                conf=conf / 100.0,
                line=line,
            )
        )
    return words


def _overlaps(a: OcrWord, b: OcrWord) -> bool:
    """Same glyphs, found twice: the boxes cover each other substantially."""
    dx = min(a.x1, b.x1) - max(a.x0, b.x0)
    dy = min(a.y1, b.y1) - max(a.y0, b.y0)
    if dx <= 0 or dy <= 0:
        return False
    smaller = min((a.x1 - a.x0) * (a.y1 - a.y0), (b.x1 - b.x0) * (b.y1 - b.y0))
    return smaller > 0 and (dx * dy) / smaller > 0.5


def _relined(word: OcrWord, known: list[OcrWord]) -> OcrWord:
    """Adopt the line of whichever known word shares the most vertical extent."""
    best, best_overlap = None, 0.0
    for other in known:
        overlap = min(word.y1, other.y1) - max(word.y0, other.y0)
        if overlap > best_overlap:
            best, best_overlap = other, overlap
    if best is None or best_overlap <= 0:
        return word
    return OcrWord(word.text, word.x0, word.y0, word.x1, word.y1, word.conf, best.line)
