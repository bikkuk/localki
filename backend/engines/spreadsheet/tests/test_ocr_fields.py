"""Extraction rules. Every one of them may find nothing; none may guess."""
import unittest

from app.ocr import document, fields
from engines.spreadsheet.tests import ocr_fixtures


class TestGermanAmounts(unittest.TestCase):
    def test_german_grammar_parses(self):
        self.assertEqual(2796.50, fields.parse_german_amount("2.796,50"))
        self.assertEqual(2796.50, fields.parse_german_amount("2.796,50 €"))
        self.assertEqual(150.0, fields.parse_german_amount("150,00"))
        self.assertEqual(-12.5, fields.parse_german_amount("-12,50"))

    def test_anglo_grammar_is_refused_not_coerced(self):
        """1,234.56 must not silently become 1.23 or 123456."""
        self.assertIsNone(fields.parse_german_amount("1,234.56"))
        self.assertIsNone(fields.parse_german_amount("2796.50"))

    def test_noise_is_refused(self):
        for junk in ("", "—", "Betrag", "19 %", "2026-0815"):
            self.assertIsNone(fields.parse_german_amount(junk))


class TestExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        image = ocr_fixtures.as_scan(ocr_fixtures.german_invoice())
        cls.found = fields.extract([document.read_page(image, 1)])
        cls.by_name = {f.name: f for f in cls.found}

    def test_the_money_fields_are_found_with_their_true_values(self):
        self.assertEqual(2350.00, self.by_name["netto"].value_num)
        self.assertEqual(446.50, self.by_name["ust_betrag"].value_num)
        self.assertEqual(2796.50, self.by_name["brutto"].value_num)

    def test_the_identifiers_are_found(self):
        self.assertEqual("2026-0815", self.by_name["rechnungsnummer"].value_text)
        self.assertEqual("14.03.2026", self.by_name["belegdatum"].value_text)
        self.assertEqual(19.0, self.by_name["ust_satz"].value_num)

    def test_every_field_carries_page_box_confidence_and_its_rule(self):
        for field in self.found:
            self.assertEqual(1, field.page_no)
            self.assertEqual(4, len(field.bbox))
            self.assertLess(field.bbox[0], field.bbox[2])
            self.assertGreater(field.confidence, 0.0)
            self.assertTrue(field.rule)

    def test_the_totals_agree_so_nothing_is_flagged(self):
        self.assertEqual("", fields.totals_disagree(self.found))


class TestRefusals(unittest.TestCase):
    def test_a_missing_label_yields_no_field_rather_than_a_guess(self):
        """No label, no field — never 'the biggest number is probably the total'."""
        image = ocr_fixtures.as_scan(ocr_fixtures.german_invoice(with_table=False))
        page = document.read_page(image, 1)
        page.text = page.text.replace("Gesamtbetrag", "XXXXXXXXXXXX")
        page.words = [w for w in page.words if "Gesamtbetrag" not in w.text]
        found = {f.name for f in fields.extract([page])}
        self.assertNotIn("brutto", found)
        self.assertIn("netto", found)

    def test_disagreeing_totals_are_reported_and_never_repaired(self):
        image = ocr_fixtures.as_scan(
            ocr_fixtures.german_invoice(netto="2.350,00", ust="446,50", brutto="9.999,99")
        )
        found = fields.extract([document.read_page(image, 1)])
        by_name = {f.name: f for f in found}
        self.assertEqual(9999.99, by_name["brutto"].value_num)   # kept, not corrected
        self.assertEqual(2350.00, by_name["netto"].value_num)
        message = fields.totals_disagree(found)
        self.assertIn("nicht", message.lower())
        self.assertNotEqual("", message)


if __name__ == "__main__":
    unittest.main()
