"""Parser coverage: known content must survive extraction, or be refused loudly.

Upstream of chunking. If a parser drops a table row, a figure or a note, nothing
downstream can recover it — and the document still looks successfully ingested.

Two defects found 2026-07-30 and fixed here:
  * a scanned (image-only) PDF returned 30 characters — the heading only — with
    no exception. Body, table and every figure lost, stored as "ingested".
  * PPTX speaker notes never reached the index: Docling drops them regardless of
    length and is the path that normally succeeds, while the fallback kept them
    only above 20 words.

Lives in this directory because it is the only one the fast suite discovers
(`unittest discover -s backend/engines/spreadsheet/tests`), even though the code
under test is `core/ai_core/memory`.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core.ai_core.memory.document_loader import DocumentLoader

FIGURE = "12.480,00"
TABLE_CELL = "Vorsteuerabzug"
TABLE_NUM = "44.840,00"
UMLAUTS = "Rückstellungen Österreich Straße"
PARAGRAPH = "§ 15 Abs. 1 UStG"
SHORT_NOTE = "Zahl noch prüfen, Stand 12.480,00 EUR vorläufig."


class DocumentParserCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    # -- fixtures -----------------------------------------------------------

    def _text_pdf(self) -> Path:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Table

        path = self.tmp / "bericht.pdf"
        styles = getSampleStyleSheet()
        SimpleDocTemplate(str(path), pagesize=A4).build([
            Paragraph("Umsatzsteuer-Voranmeldung 2024", styles["Heading1"]),
            Paragraph(f"Nach {PARAGRAPH} abzugsberechtigt. Sondervorauszahlung {FIGURE} EUR.",
                      styles["BodyText"]),
            Paragraph(f"Betrifft {UMLAUTS}.", styles["BodyText"]),
            Table([["Position", "Betrag"], [TABLE_CELL, TABLE_NUM]]),
        ])
        return path

    def _scanned_pdf(self) -> Path:
        """Image-only PDF — text rendered as pixels, no text layer."""
        from PIL import Image, ImageDraw

        path = self.tmp / "scan.pdf"
        image = Image.new("RGB", (1240, 1754), "white")
        draw = ImageDraw.Draw(image)
        draw.text((80, 80), f"Sondervorauszahlung {FIGURE} EUR", fill="black")
        image.save(path, "PDF", resolution=150.0)
        return path

    def _pptx(self, note: str) -> Path:
        from pptx import Presentation
        from pptx.util import Inches

        path = self.tmp / "praesentation.pptx"
        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[5])
        slide.shapes.title.text = "Umsatzsteuer 2024"
        frame = slide.shapes.add_textbox(Inches(0.5), Inches(2), Inches(8), Inches(2)).text_frame
        frame.text = f"Sondervorauszahlung {FIGURE} EUR"
        slide.notes_slide.notes_text_frame.text = note
        prs.save(path)
        return path

    # -- readable formats keep everything -----------------------------------

    def test_text_pdf_keeps_prose_table_and_umlauts(self) -> None:
        _kind, text = DocumentLoader.load(self._text_pdf())
        for marker in (FIGURE, PARAGRAPH, UMLAUTS, TABLE_CELL, TABLE_NUM):
            self.assertIn(marker, text, f"missing from extracted PDF text: {marker!r}")

    def test_docx_keeps_prose_and_table(self) -> None:
        from docx import Document

        path = self.tmp / "bericht.docx"
        doc = Document()
        doc.add_paragraph(f"Nach {PARAGRAPH} abzugsberechtigt. Sondervorauszahlung {FIGURE} EUR.")
        doc.add_paragraph(f"Betrifft {UMLAUTS}.")
        table = doc.add_table(rows=2, cols=2)
        table.cell(0, 0).text, table.cell(0, 1).text = "Position", "Betrag"
        table.cell(1, 0).text, table.cell(1, 1).text = TABLE_CELL, TABLE_NUM
        doc.save(path)

        _kind, text = DocumentLoader.load(path)
        for marker in (FIGURE, PARAGRAPH, UMLAUTS, TABLE_CELL, TABLE_NUM):
            self.assertIn(marker, text, f"missing from extracted DOCX text: {marker!r}")

    def test_html_keeps_content_and_strips_chrome(self) -> None:
        path = self.tmp / "seite.html"
        path.write_text(
            f"<html><body><nav>NAV-WEG</nav><p>Sondervorauszahlung {FIGURE} EUR.</p>"
            f"<p>Betrifft {UMLAUTS}.</p><footer>FOOTER-WEG</footer></body></html>",
            encoding="utf-8",
        )
        _kind, text = DocumentLoader.load(path)
        self.assertIn(FIGURE, text)
        self.assertIn(UMLAUTS, text)
        self.assertNotIn("NAV-WEG", text)
        self.assertNotIn("FOOTER-WEG", text)

    # -- the two fixed defects ----------------------------------------------

    def test_scanned_pdf_is_refused_not_silently_empty(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            DocumentLoader.load(self._scanned_pdf())
        message = str(ctx.exception)
        self.assertIn("scan.pdf", message)
        self.assertIn("kein text", message.casefold())
        self.assertIn("scan ohne textebene", message.casefold())
        self.assertIn("NICHT aufgenommen", message)

    def test_short_speaker_note_survives(self) -> None:
        """Seven words — the length the old >20-word rule discarded."""
        _kind, text = DocumentLoader.load(self._pptx(SHORT_NOTE))
        self.assertIn("12.480,00 EUR vorläufig", text)
        self.assertIn(FIGURE, text, "slide body must still be present alongside the note")

    def test_long_speaker_note_survives(self) -> None:
        long_note = (
            "Bitte beachten Sie dass die Sondervorauszahlung fuer das Wirtschaftsjahr "
            "zweitausendvierundzwanzig noch nicht endgueltig abgestimmt ist und daher "
            "unter Vorbehalt steht bis die Abstimmung mit dem Mandanten erfolgt ist."
        )
        _kind, text = DocumentLoader.load(self._pptx(long_note))
        self.assertIn("unter Vorbehalt", text)

    def test_notes_are_attributed_to_their_slide(self) -> None:
        _kind, text = DocumentLoader.load(self._pptx(SHORT_NOTE))
        self.assertIn("Folie 1", text)


if __name__ == "__main__":
    unittest.main()
