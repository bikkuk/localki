from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

# Thread-local storage for the most recent DoclingResult so service.py can
# retrieve it after calling load() without changing the load() return type.
_docling_local = threading.local()


def get_last_docling_result():
    """Return the DoclingResult from the most recent Docling call in this thread, or None."""
    return getattr(_docling_local, "result", None)


# Same pattern for OCR (5.3): load() returns text, but the intake caller needs
# the pages — with their boxes, confidences and tables — to persist an ERKANNT
# figure's provenance. Taking it clears it, so a later non-scanned document in
# the same thread can never inherit the previous file's pages.
_ocr_local = threading.local()


def take_last_ocr_pages():
    """Return and CLEAR the pages from the most recent OCR call in this thread."""
    pages = getattr(_ocr_local, "pages", None)
    _ocr_local.pages = None
    return pages


# And once more for audio (5.4). Same reasoning, same trap: an unconsumed
# transcript left here would be recorded as the NEXT document's provenance.
_audio_local = threading.local()


def take_last_audio_transcript():
    """Return and CLEAR the Transcript from the most recent audio call."""
    transcript = getattr(_audio_local, "transcript", None)
    _audio_local.transcript = None
    return transcript

SupportedDocumentType = Literal["txt", "md", "pdf", "docx", "image", "epub", "pptx", "html", "htm", "audio"]

# Spreadsheets (.xlsx/.xls) are deliberately NOT supported here: the
# Spreadsheet Evidence Engine (/api/spreadsheet) is the only numeric
# authority; flattening workbooks to prose invites numeric hallucination
# (PROJECT.md Task 1.5).
SUPPORTED_SUFFIXES: dict[str, SupportedDocumentType] = {
    ".txt": "txt",
    ".md": "md",
    ".pdf": "pdf",
    ".docx": "docx",
    ".epub": "epub",
    ".pptx": "pptx",
    ".html": "html",
    ".htm": "htm",
    ".mp3": "audio",
    ".wav": "audio",
    ".m4a": "audio",
    ".ogg": "audio",
    ".flac": "audio",
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".tiff": "image",
    ".tif": "image",
    ".bmp": "image",
    ".webp": "image",
}


class UnsupportedDocumentError(ValueError):
    pass


# A page of German prose runs 1500-3000 characters. A page that is purely an
# image yields close to nothing. 100 chars/page averaged over the document is
# far below any real text page and far above the noise a failed OCR pass emits.
_MIN_PDF_CHARS_PER_PAGE = 100


def _pdf_page_count(file_path: Path) -> int:
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(file_path)).pages) or 1
    except Exception:
        return 1


def _embedded_text(file_path: Path, numbered: bool = False) -> str:
    """The PDF's own text layer, read WITHOUT OCR. Empty means it is a scan."""
    try:
        from pypdf import PdfReader
        pages = []
        for index, page in enumerate(PdfReader(str(file_path)).pages, start=1):
            page_text = (page.extract_text() or "").strip()
            if page_text:
                pages.append(f"[PAGE:{index}]\n{page_text}" if numbered else page_text)
        return _norm_ws("\n\n".join(pages))
    except Exception as exc:
        logger.warning("Textebene von %s nicht lesbar (%s)", file_path.name, exc)
        return ""


def _has_enough_text(file_path: Path, text: str) -> bool:
    """Does this PDF carry a usable text layer? One threshold, two callers."""
    pages = _pdf_page_count(file_path)
    if pages <= 0:
        return bool((text or "").strip())
    return len((text or "").strip()) / pages >= _MIN_PDF_CHARS_PER_PAGE


def _ocr_text(file_path: Path) -> str:
    """Read a scan with app.ocr (5.3). Raises the German OCR refusals as-is."""
    from app.ocr.document import read_document

    pages = read_document(file_path)
    _ocr_local.pages = pages
    return _norm_ws(
        "\n\n".join(f"[PAGE:{p.page_no}]\n{p.text}" for p in pages if p.text.strip())
    )


def _assert_pdf_is_readable(file_path: Path, text: str) -> None:
    """Refuse a PDF that carries no usable text layer.

    Measured 2026-07-30: an image-only (scanned) PDF returned **30 characters**
    — the heading only — with no exception anywhere. Body, table and every
    figure were gone, and the document was stored as successfully ingested.
    Every later question about it then answers "nicht in den Dokumenten", which
    reads as the app being wrong rather than the file being unreadable.

    Docling's OCR does run; it simply produces almost nothing on a scan and
    nobody checks. So check. Refusing here is the same posture the engine takes
    for an incomplete sheet: say what is wrong, in German, instead of quietly
    indexing an empty document.
    """
    if _has_enough_text(file_path, text):
        return
    pages = _pdf_page_count(file_path)
    raise ValueError(
        f"Aus '{file_path.name}' konnte praktisch kein Text gelesen werden "
        f"({len(text.strip())} Zeichen auf {pages} Seite(n)). "
        "Vermutlich ein Scan ohne Textebene. Die Datei wurde NICHT aufgenommen — "
        "sonst waere sie als durchsuchbar hinterlegt, ohne Inhalt zu haben. "
        "Bitte eine Version mit Textebene verwenden (oder Texterkennung vorschalten)."
    )


def _pptx_speaker_notes(file_path: Path) -> list[str]:
    """Every speaker note in the deck, with its slide number.

    Extracted separately because neither extraction path captures them
    reliably: Docling drops notes entirely regardless of length, and it is the
    path that normally succeeds. In a tax deck the commentary on a figure
    usually lives in the notes ("Zahl noch pruefen, Stand 12.480,00 EUR
    vorlaeufig"), so losing them loses the caveat while keeping the number.
    """
    try:
        from pptx import Presentation
        prs = Presentation(str(file_path))
    except Exception:  # pragma: no cover - unreadable deck fails in the main path
        return []
    notes: list[str] = []
    for index, slide in enumerate(prs.slides, start=1):
        if not slide.has_notes_slide:
            continue
        frame = slide.notes_slide.notes_text_frame
        if frame is None:
            continue
        raw = (frame.text or "").strip()
        if raw:
            notes.append(f"[Folie {index} — Notizen]\n{raw}")
    return notes


def _norm_ws(text: str) -> str:
    """Normalise whitespace: collapse tabs/spaces, normalise line endings,
    collapse 3+ blank lines to 2. The chunker repeats this step, but normalising
    here ensures the TextRank summary path also receives clean text."""
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


class DocumentLoader:
    @classmethod
    def detect_type(cls, file_path: Path) -> SupportedDocumentType:
        suffix = file_path.suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise UnsupportedDocumentError(f"unsupported file type: {suffix}")
        return SUPPORTED_SUFFIXES[suffix]

    @classmethod
    def load(cls, file_path: Path) -> tuple[SupportedDocumentType, str]:
        # Only the file being loaded right now may leave OCR pages behind.
        # Without this, a scan whose pages nobody consumed stays in the
        # thread-local, and the NEXT document — a .docx, a text PDF — picks
        # them up and gets the scan's boxes recorded as its own provenance.
        _ocr_local.pages = None
        _audio_local.transcript = None
        doc_type = cls.detect_type(file_path)

        if doc_type in {"txt", "md"}:
            return doc_type, file_path.read_text(encoding="utf-8", errors="ignore")

        if doc_type == "pdf":
            # 5.3: decide on the EMBEDDED text layer, before any OCR runs.
            #
            # Docling has its own OCR and it is quite capable of producing
            # readable text from a scan — measured 2026-07-31: 464 characters
            # from a page whose embedded layer holds 0. Gating on Docling's
            # output therefore hides scans from us entirely. And Docling
            # returns prose only: no per-word box, no confidence, nothing an
            # ERKANNT figure could cite. So the question is not "did some OCR
            # manage to read this" but "does this file carry real text".
            if _has_enough_text(file_path, _embedded_text(file_path)):
                text = ""
                try:
                    from core.ai_core.memory.docling_ingestor import ingest_pdf
                    dr = ingest_pdf(file_path)
                    _docling_local.result = dr
                    text = _norm_ws(dr.markdown_text)
                except Exception as _e:
                    _docling_local.result = None
                    logger.warning("Docling PDF failed for %s (%s) — falling back to pypdf",
                                   file_path.name, _e)
                    text = _embedded_text(file_path, numbered=True)
            else:
                text = _ocr_text(file_path)
            _assert_pdf_is_readable(file_path, text)
            return doc_type, text

        if doc_type == "docx":
            try:
                from core.ai_core.memory.docling_ingestor import ingest_docx
                dr = ingest_docx(file_path)
                _docling_local.result = dr
                return doc_type, _norm_ws(dr.markdown_text)
            except Exception as _e:
                _docling_local.result = None
                logger.warning("Docling DOCX failed for %s (%s) — falling back to python-docx", file_path.name, _e)
            from docx import Document as DocxDoc
            doc = DocxDoc(str(file_path))
            parts = []
            for para in doc.paragraphs:
                txt = para.text.strip()
                if not txt:
                    continue
                if para.style.name.startswith("Heading"):
                    parts.append("\n\n## " + txt + "\n\n")
                else:
                    parts.append(txt)
            for table in doc.tables:
                for row in table.rows:
                    row_text = " | ".join(
                        cell.text.strip() for cell in row.cells if cell.text.strip()
                    )
                    if row_text:
                        parts.append(row_text)
            return doc_type, _norm_ws("\n\n".join(parts))

        if doc_type == "epub":
            import ebooklib
            from ebooklib import epub
            from bs4 import BeautifulSoup
            book = epub.read_epub(str(file_path))
            parts = []
            for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT):
                soup = BeautifulSoup(item.get_content(), 'html.parser')
                text = soup.get_text(separator='\n', strip=True)
                if text.strip():
                    parts.append(text)
            return doc_type, _norm_ws('\n\n'.join(parts))

        if doc_type == "pptx":
            slides_text = ""
            try:
                from core.ai_core.memory.docling_ingestor import ingest_pptx as docling_ingest_pptx
                dr = docling_ingest_pptx(file_path)
                _docling_local.result = dr
                slides_text = _norm_ws(dr.markdown_text)
            except Exception as _e:
                _docling_local.result = None
                logger.warning("Docling PPTX failed for %s (%s) — falling back to pptx_ingestor", file_path.name, _e)
                from core.ai_core.memory.pptx_ingestor import ingest_pptx
                slides_text = _norm_ws('\n\n'.join(ingest_pptx(str(file_path))))
            # Notes are appended here rather than left to either extractor:
            # whichever path ran, they are otherwise lost (see _pptx_speaker_notes).
            notes = [note for note in _pptx_speaker_notes(file_path) if note not in slides_text]
            if notes:
                slides_text = _norm_ws('\n\n'.join([slides_text, *notes]))
            return doc_type, slides_text

        if doc_type in ("html", "htm"):
            from bs4 import BeautifulSoup
            html_content = file_path.read_text(encoding='utf-8', errors='replace')
            soup = BeautifulSoup(html_content, 'html.parser')
            for tag in soup(['script', 'style', 'nav', 'footer', 'header', 'aside']):
                tag.decompose()
            text = soup.get_text(separator='\n', strip=True)
            text = re.sub(r'\n{3,}', '\n\n', text)
            return doc_type, text

        if doc_type == "audio":
            # 5.4. The openai-whisper stub that stood here could not reach
            # this machine's GPU (torch is CPU-only by design), hardcoded
            # German, and returned a flat blob with no timestamps — so
            # nothing downstream could point back into the recording.
            from app.audio.transcribe import transcribe_file

            transcript = transcribe_file(file_path)
            _audio_local.transcript = transcript
            return doc_type, _norm_ws(transcript.text)

        if doc_type == "image":
            # 5.3: through app.ocr, so a photographed Beleg gets the same
            # layout handling and the same per-word provenance as a scanned
            # PDF. The old path called image_to_string directly, which returns
            # no boxes and no confidences — nothing an ERKANNT fact could cite.
            text = _ocr_text(file_path)
            if not text.strip():
                raise ValueError(
                    f"Auf „{file_path.name}“ wurde kein Text erkannt. "
                    "Moeglicherweise ist das Bild leer, zu unscharf oder handschriftlich."
                )
            return doc_type, text

        raise UnsupportedDocumentError(f"no handler for {doc_type}")

    @classmethod
    def supported_glob_patterns(cls) -> list[str]:
        return [f"*{ext}" for ext in SUPPORTED_SUFFIXES]
