from __future__ import annotations

from pathlib import Path


def ingest_pptx(file_path: str) -> list[str]:
    """
    Extract text from a PowerPoint file. One chunk per slide, empty slides skipped.
    Each chunk is prefixed with [Folie N]. Speaker notes are appended as a
    [Notizen] block whenever they are present.

    The previous rule kept notes only above 20 words, which discarded precisely
    the short caveats that carry the most meaning in a tax deck — a seven-word
    "Zahl noch pruefen, Stand 12.480,00 EUR vorlaeufig" was dropped while the
    number on the slide was kept. Losing the caveat and keeping the figure is
    the worst of the two outcomes.
    """
    from pptx import Presentation

    prs = Presentation(str(file_path))
    chunks: list[str] = []

    for i, slide in enumerate(prs.slides, start=1):
        lines: list[str] = []

        for shape in slide.shapes:
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                text = para.text.strip()
                if text:
                    lines.append(text)

        notes_text = ""
        if slide.has_notes_slide:
            notes_tf = slide.notes_slide.notes_text_frame
            if notes_tf:
                raw = notes_tf.text.strip()
                if raw:
                    notes_text = raw

        if not lines and not notes_text:
            continue

        chunk_parts = [f"[Folie {i}]"] + lines
        if notes_text:
            chunk_parts.append(f"[Notizen]\n{notes_text}")

        chunks.append("\n".join(chunk_parts))

    return chunks
