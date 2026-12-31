"""What 5.3 recognised becomes a Beleg — and what it distrusted does not."""
from decimal import Decimal

from app.core.config import settings
from app.datev import export_inputs
from app.ocr import store as ocr_store
from app.ocr.document import OcrPage
from app.ocr.fields import BelegField
from engines.spreadsheet.tests.test_learn_store import _StoreCase


def _field(name, value_text, value_num=None, confidence=0.99):
    return BelegField(name=name, value_text=value_text, value_num=value_num,
                      page_no=1, bbox=(0.0, 0.0, 10.0, 10.0),
                      confidence=confidence, rule="test")


def _page():
    return OcrPage(page_no=1, width=1240, height=1754, text="Rechnung",
                   mean_confidence=0.97)


class _InputsCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self._patch_path(ocr_store, "db_path")

    def store(self, document_id="doc-1", **over):
        found = [
            _field("lieferant", over.get("lieferant", "Telekom Deutschland GmbH")),
            _field("brutto", over.get("brutto", "1.234,56"), 1234.56,
                   over.get("brutto_confidence", 0.99)),
            _field("belegdatum", over.get("belegdatum", "21.02.2026")),
            _field("rechnungsnummer", over.get("rechnungsnummer", "RE-2026-0001")),
        ]
        ocr_store.save_document("muster-gmbh", document_id, f"{document_id}.pdf",
                                [_page()], found)


class TestParsing(_StoreCase):
    def test_german_amounts_become_exact_decimals(self):
        self.assertEqual(Decimal("1234.56"), export_inputs.parse_amount("1.234,56"))
        self.assertEqual(Decimal("24.95"), export_inputs.parse_amount("24,95 €"))
        self.assertEqual(Decimal("5950.00"), export_inputs.parse_amount("5.950,00"))

    def test_an_anglo_amount_is_not_guessed_at(self):
        self.assertIsNone(export_inputs.parse_amount("1,234.56"))

    def test_junk_is_none_rather_than_zero(self):
        self.assertIsNone(export_inputs.parse_amount(""))
        self.assertIsNone(export_inputs.parse_amount("etwa 1000"))

    def test_the_amount_never_passes_through_a_float(self):
        """0.1 + 0.2 style drift must be impossible by construction."""
        self.assertEqual(Decimal("0.07"), export_inputs.parse_amount("0,07"))
        self.assertEqual("0.07", str(export_inputs.parse_amount("0,07")))


class TestCollecting(_InputsCase):
    def test_a_recognised_beleg_becomes_a_beleg(self):
        self.store()
        beleg, = export_inputs.collect_belege("muster-gmbh", "20260201", "20260228")
        self.assertEqual("doc-1", beleg.document_id)
        self.assertEqual("Telekom Deutschland GmbH", beleg.lieferant)
        self.assertEqual(Decimal("1234.56"), beleg.brutto)
        self.assertEqual("21.02.2026", beleg.belegdatum)
        self.assertEqual("RE-2026-0001", beleg.rechnungsnummer)

    def test_a_figure_below_the_confidence_floor_never_becomes_an_amount(self):
        floor = float(settings.ocr_min_confidence)
        self.store(brutto_confidence=floor - 0.2)
        beleg, = export_inputs.collect_belege("muster-gmbh", "20260201", "20260228")
        self.assertIsNone(beleg.brutto)

    def test_a_beleg_at_the_floor_is_trusted(self):
        self.store(brutto_confidence=float(settings.ocr_min_confidence))
        beleg, = export_inputs.collect_belege("muster-gmbh", "20260201", "20260228")
        self.assertEqual(Decimal("1234.56"), beleg.brutto)

    def test_a_document_with_no_fields_still_appears_so_it_can_be_reported(self):
        ocr_store.save_document("muster-gmbh", "leer", "leer.pdf", [_page()], [])
        ids = [b.document_id
               for b in export_inputs.collect_belege("muster-gmbh", "1", "2")]
        self.assertIn("leer", ids)

    def test_another_mandant_is_never_collected(self):
        self.store()
        self.assertEqual([], export_inputs.collect_belege("schmidt-gmbh", "1", "2"))
