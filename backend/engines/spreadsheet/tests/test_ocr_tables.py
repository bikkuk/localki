import unittest

from app.ocr import document, layout, tables
from app.ocr.engine import read_words
from engines.spreadsheet.tests import ocr_fixtures


class TestTableStructure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = ocr_fixtures.as_scan(ocr_fixtures.german_invoice())
        cls.words = read_words(cls.image)
        regions = layout.regions(cls.image)
        cls.region = next(r for r in regions if r.kind == "table")
        cls.table = tables.read_table(cls.image, cls.region, cls.words)

    def test_the_grid_matches_the_drawn_table(self):
        self.assertIsNotNone(self.table)
        self.assertEqual(4, self.table.n_cols)
        self.assertEqual(4, self.table.n_rows)

    def test_the_header_row_is_the_drawn_header(self):
        header = [cell.lower() for cell in self.table.cells[0]]
        self.assertIn("position", header[0])
        self.assertIn("betrag", header[-1])

    def test_a_body_cell_lands_in_the_right_column(self):
        row = next(r for r in self.table.cells if r and "Beratung" in r[0])
        self.assertIn("10", row[1])
        self.assertIn("1.200,00", row[3])

    def test_as_text_is_row_per_line(self):
        lines = self.table.as_text().splitlines()
        self.assertEqual(4, len(lines))
        self.assertIn("|", lines[0])


class TestTableOnThePage(unittest.TestCase):
    def test_read_page_attaches_the_table(self):
        page = document.read_page(ocr_fixtures.as_scan(ocr_fixtures.german_invoice()), 1)
        self.assertEqual(1, len(page.tables))
        self.assertEqual(4, page.tables[0].n_cols)

    def test_a_page_without_a_table_has_none(self):
        image = ocr_fixtures.as_scan(ocr_fixtures.german_invoice(with_table=False))
        page = document.read_page(image, 1)
        self.assertEqual([], page.tables)


if __name__ == "__main__":
    unittest.main()
