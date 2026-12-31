"""The §2 regression, stated as a test: German must survive the reader.

DeepDoc's recognizer dictionary has no o-umlaut, no eszett, no A/O-umlaut and
no Euro sign. If anyone ever swaps Tesseract out for it, this fails.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app.ocr import engine, render
from engines.spreadsheet.tests import ocr_fixtures


class TestGermanSurvivesOcr(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.words = engine.read_words(ocr_fixtures.as_scan(ocr_fixtures.german_invoice()))
        cls.text = " ".join(word.text for word in cls.words)

    def test_umlauts_eszett_and_euro_survive(self):
        for needle in ("Größler", "Söhne", "Straße", "gemäß", "München", "€"):
            self.assertIn(needle, self.text, f"{needle!r} ging bei der Texterkennung verloren")

    def test_the_german_amount_survives_with_its_separators(self):
        self.assertIn("2.796,50", self.text)

    def test_every_word_carries_a_box_and_a_confidence(self):
        self.assertGreater(len(self.words), 30)
        for word in self.words:
            self.assertLess(word.x0, word.x1)
            self.assertLess(word.y0, word.y1)
            self.assertGreaterEqual(word.conf, 0.0)
            self.assertLessEqual(word.conf, 1.0)

    def test_a_word_against_a_table_border_is_not_lost(self):
        """Found 2026-07-31: the default segmentation returned this word's box
        BLANK at confidence 95 — detected, then thrown away. The sparse-text
        second pass recovers it. A word that vanishes silently is the OCR form
        of the row truncation trust repair 2.1 removed."""
        header = [w for w in self.words if 455 <= w.cy <= 515]
        self.assertIn("Betrag", [w.text for w in header])

    def test_a_clean_render_reads_with_high_confidence(self):
        words = engine.read_words(ocr_fixtures.german_invoice())
        mean = sum(w.conf for w in words) / len(words)
        self.assertGreater(mean, 0.80)


class TestTesseractMissing(unittest.TestCase):
    def test_missing_binary_refuses_in_german(self):
        import pytesseract

        with mock.patch.object(engine, "_image_to_data",
                               side_effect=pytesseract.TesseractNotFoundError()):
            with self.assertRaises(engine.TesseractMissingError) as ctx:
                engine.read_words(Image.new("RGB", (40, 20), "white"))
        message = str(ctx.exception)
        self.assertIn("Texterkennung", message)
        self.assertIn("Tesseract", message)
        self.assertNotIn("Traceback", message)


class TestRender(unittest.TestCase):
    def test_an_image_only_pdf_renders_at_its_native_resolution(self):
        """Never upscale a scan. Measured 2026-07-31: the same table that
        reconstructs perfectly at the source's own 1240 px degrades into noise
        when forced up to 300 dpi. Interpolated pixels add no information and
        blur the glyph edges OCR depends on."""
        with tempfile.TemporaryDirectory() as tmp:
            pdf = ocr_fixtures.as_pdf(ocr_fixtures.german_invoice(), Path(tmp) / "scan.pdf")
            pages = render.render_pages(Path(pdf))
        self.assertEqual(1, len(pages))
        self.assertLessEqual(abs(pages[0].width - 1240), 2)

    def test_a_pdf_without_an_embedded_image_renders_at_the_configured_dpi(self):
        """Vector text has no native resolution to preserve, so the ceiling
        does not apply and the configured DPI is used."""
        import pypdfium2

        from app.core.config import settings

        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "vector.pdf"
            document = pypdfium2.PdfDocument.new()
            document.new_page(595, 842)
            document.save(str(pdf))
            pages = render.render_pages(pdf)
        expected = 595 * settings.ocr_dpi / 72
        self.assertLess(abs(pages[0].width - expected), 3)

    def test_an_image_file_passes_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            png = Path(tmp) / "beleg.png"
            ocr_fixtures.german_invoice().save(png)
            pages = render.render_pages(png)
        self.assertEqual(1, len(pages))
        self.assertEqual(1240, pages[0].width)


if __name__ == "__main__":
    unittest.main()
