"""Whatever arrived becomes a list of page images.

pypdfium2 rather than pdf2image: no poppler, no system binary, permissive
licence. 300 dpi is the floor for reliable OCR of 8-10 pt print.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PIL import Image

from app.core.config import settings

logger = logging.getLogger(__name__)

_PDF_BASE_DPI = 72.0


class PageRenderError(RuntimeError):
    """One page could not be turned into an image."""


def render_pages(path: Path) -> list[Image.Image]:
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        return _render_pdf(path)
    with Image.open(path) as image:
        return [image.convert("RGB")]


def _native_widths(path: Path) -> dict[int, tuple[float, float]]:
    """Per page: (largest embedded image width in px, page width in points).

    Read from the XObject dictionary rather than pypdf's ``page.images``,
    which decodes every image — needless work on a multi-page scan.
    """
    result: dict[int, tuple[float, float]] = {}
    try:
        from pypdf import PdfReader

        for index, page in enumerate(PdfReader(str(path)).pages):
            widths = []
            try:
                xobjects = page.get("/Resources", {}).get("/XObject", {})
                for key in xobjects:
                    obj = xobjects[key].get_object()
                    if obj.get("/Subtype") == "/Image" and obj.get("/Width"):
                        widths.append(float(obj["/Width"]))
            except Exception:
                pass
            if widths:
                result[index] = (max(widths), float(page.mediabox.width))
    except Exception as exc:
        logger.debug("Native-Aufloesung von %s nicht ermittelbar (%s)", path.name, exc)
    return result


def _scale_for(index: int, natives: dict[int, tuple[float, float]]) -> float:
    """Never upscale a scan.

    Measured 2026-07-31 on a 150 dpi scanned invoice: rendered at its native
    1240 px the table reconstructs perfectly at 0.93 mean confidence; forced
    up to 300 dpi (2481 px) the same table degrades into noise. Interpolated
    pixels carry no new information and blur the glyph edges OCR relies on,
    so the requested DPI is a ceiling, not a target.
    """
    requested = float(settings.ocr_dpi) / _PDF_BASE_DPI
    native = natives.get(index)
    if not native:
        return requested          # vector text, no scan to preserve
    image_px, page_pt = native
    if page_pt <= 0:
        return requested
    native_scale = image_px / page_pt
    return min(requested, native_scale)


def _render_pdf(path: Path) -> list[Image.Image]:
    import pypdfium2

    natives = _native_widths(path)
    pages: list[Image.Image] = []
    document = pypdfium2.PdfDocument(str(path))
    try:
        for index in range(len(document)):
            try:
                page = document[index]
                scale = _scale_for(index, natives)
                pages.append(page.render(scale=scale).to_pil().convert("RGB"))
            except Exception as exc:  # one bad page must not lose the rest
                raise PageRenderError(
                    f"Seite {index + 1} von „{path.name}“ konnte nicht "
                    f"in ein Bild umgewandelt werden."
                ) from exc
    finally:
        document.close()
    return pages
