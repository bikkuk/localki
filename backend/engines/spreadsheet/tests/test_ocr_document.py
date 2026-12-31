import tempfile
import unittest
from pathlib import Path

from app.ocr import document, layout
from engines.spreadsheet.tests import ocr_fixtures


class TestLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = ocr_fixtures.as_scan(ocr_fixtures.german_invoice())
        cls.regions = layout.regions(cls.image)

    def test_the_table_is_found(self):
        tables = [r for r in self.regions if r.kind == "table"]
        self.assertEqual(1, len(tables))
        self.assertGreater(tables[0].score, 0.5)

    def test_regions_do_not_overlap_after_resolution(self):
        """Overlapping candidates are resolved by score — one region per area."""
        for i, a in enumerate(self.regions):
            for b in self.regions[i + 1:]:
                overlap_x = min(a.x1, b.x1) - max(a.x0, b.x0)
                overlap_y = min(a.y1, b.y1) - max(a.y0, b.y0)
                if overlap_x <= 0 or overlap_y <= 0:
                    continue
                smaller = min((a.x1 - a.x0) * (a.y1 - a.y0), (b.x1 - b.x0) * (b.y1 - b.y0))
                self.assertLess((overlap_x * overlap_y) / smaller, 0.5,
                                f"{a.kind} und {b.kind} ueberlappen sich stark")


class TestPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        png = Path(cls._tmp.name) / "beleg.png"
        ocr_fixtures.as_scan(ocr_fixtures.german_invoice()).save(png)
        cls.pages = document.read_document(png)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_one_page_with_content_and_a_confidence(self):
        self.assertEqual(1, len(self.pages))
        page = self.pages[0]
        self.assertEqual(1, page.page_no)
        self.assertGreater(len(page.text), 200)
        self.assertGreater(page.mean_confidence, 0.6)

    def test_the_page_footer_is_dropped_from_the_text(self):
        """'Seite 1 von 1' is page furniture; indexing it pollutes retrieval."""
        self.assertNotIn("Seite 1 von 1", self.pages[0].text)

    def test_reading_order_is_top_to_bottom(self):
        text = self.pages[0].text
        self.assertLess(text.index("RECHNUNG"), text.index("Gesamtbetrag"))
        self.assertLess(text.index("Rechnungsnummer"), text.index("Zwischensumme"))


if __name__ == "__main__":
    unittest.main()
