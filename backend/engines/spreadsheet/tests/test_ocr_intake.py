"""A scan stops being a dead end; a Beleg becomes an ERKANNT fact."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.harness.facts import FactStore
from app.harness.tools import ToolContext
from app.ocr import store
from engines.spreadsheet.tests import ocr_fixtures


class TestScannedPdfIsRead(unittest.TestCase):
    def test_an_image_only_pdf_yields_text_instead_of_a_refusal(self):
        from core.ai_core.memory.document_loader import DocumentLoader

        with tempfile.TemporaryDirectory() as tmp:
            pdf = ocr_fixtures.as_pdf(
                ocr_fixtures.as_scan(ocr_fixtures.german_invoice()), Path(tmp) / "scan.pdf"
            )
            doc_type, text = DocumentLoader.load(Path(pdf))
        self.assertEqual("pdf", doc_type)
        self.assertIn("Gesamtbetrag", text)
        self.assertIn("2.796,50", text)

    def test_a_later_document_never_inherits_the_previous_scans_pages(self):
        """Found by the fast-suite store guard 2026-07-31.

        The OCR pages live in a thread-local, and nothing forces a caller to
        consume them. A scan whose pages went unread would otherwise still be
        sitting there when the next file loads, and that file would have the
        scan's boxes and confidences recorded as its own provenance — a wrong
        crop under a right-looking figure, which is worse than no crop.
        """
        from core.ai_core.memory.document_loader import (
            DocumentLoader,
            take_last_ocr_pages,
        )

        with tempfile.TemporaryDirectory() as tmp:
            scan = ocr_fixtures.as_pdf(
                ocr_fixtures.as_scan(ocr_fixtures.german_invoice()), Path(tmp) / "scan.pdf"
            )
            DocumentLoader.load(Path(scan))          # pages deliberately NOT taken

            plain = Path(tmp) / "notiz.txt"
            plain.write_text("Eine ganz gewoehnliche Textdatei.", encoding="utf-8")
            DocumentLoader.load(plain)

        self.assertIsNone(take_last_ocr_pages())

    def test_a_blank_scan_is_still_refused(self):
        from PIL import Image

        from core.ai_core.memory.document_loader import DocumentLoader

        with tempfile.TemporaryDirectory() as tmp:
            blank = Image.new("RGB", (1240, 1754), "white")
            pdf = ocr_fixtures.as_pdf(blank, Path(tmp) / "leer.pdf")
            with self.assertRaises(ValueError) as ctx:
                DocumentLoader.load(Path(pdf))
        self.assertIn("Text", str(ctx.exception))


class TestBelegFieldsTool(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "localki.sqlite3"
        from app.core import central_db

        central_db.run_migrations(self.db, app_build="test")
        self._patch = mock.patch.object(store, "db_path", return_value=self.db)
        self._patch.start()

        from app.ocr import document, fields

        image = ocr_fixtures.as_scan(ocr_fixtures.german_invoice())
        pages = [document.read_page(image, 1)]
        store.save_document("muster-gmbh", "scan.pdf", str(self.db), pages,
                            fields.extract(pages))

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def test_the_tool_registers_erkannt_facts_with_page_and_box(self):
        from app.harness import tools

        facts = FactStore()
        result = tools.beleg_fields(
            {"document_id": "scan.pdf"}, ToolContext(project_id="muster-gmbh", store=facts)
        )
        self.assertTrue(result.facts)
        for fact in result.facts:
            self.assertEqual("ERKANNT", fact.badge)
            self.assertEqual(1, fact.source.page)
            self.assertEqual(4, len(fact.source.bbox))
            self.assertGreater(fact.source.confidence, 0.0)
        self.assertIn("2.796,50", " ".join(f.display for f in result.facts))

    def test_a_below_floor_field_registers_no_fact_at_all(self):
        """Not a caveat next to a number — no number (spec §6)."""
        from app.core.config import settings
        from app.harness import tools

        facts = FactStore()
        with mock.patch.object(settings, "ocr_min_confidence", 0.999):
            result = tools.beleg_fields(
                {"document_id": "scan.pdf"}, ToolContext(project_id="muster-gmbh", store=facts)
            )
        self.assertEqual([], result.facts)
        self.assertEqual("warn", result.tick)
        self.assertIn("nicht sicher", result.text_de.lower())

    def test_another_mandant_gets_nothing(self):
        from app.harness import tools

        facts = FactStore()
        result = tools.beleg_fields(
            {"document_id": "scan.pdf"}, ToolContext(project_id="schmidt-gmbh", store=facts)
        )
        self.assertEqual([], result.facts)


class TestRegistry(unittest.TestCase):
    def test_the_tool_is_advertised_to_the_model_and_in_the_empty_state(self):
        from app.harness import registry

        names = [spec.name for spec in registry.model_tools()]
        self.assertIn("documents.beleg_fields", names)
        self.assertTrue(any("Beleg" in line for line in registry.empty_state_lines()))


if __name__ == "__main__":
    unittest.main()
