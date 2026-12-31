"""ERKANNT is a lighter promise than VERIFIZIERT, and it cannot be laundered."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.harness.facts import FactSource, FactStore
from app.ocr import store
from app.ocr.fields import BelegField


class TestBadgeCannotBeLaundered(unittest.TestCase):
    def test_derive_over_an_erkannt_input_stays_erkannt(self):
        facts = FactStore()
        verified = facts.register(1000.0, "VERIFIZIERT", FactSource(tool="spreadsheet.query"))
        recognised = facts.register(
            250.0, "ERKANNT",
            FactSource(tool="documents.beleg_fields", page=2, bbox=(1.0, 2.0, 3.0, 4.0),
                       confidence=0.91),
        )
        result = facts.derive("sum", [verified.id, recognised.id])
        self.assertEqual("ERKANNT", result.badge)
        self.assertEqual(1250.0, result.value)

    def test_ocr_provenance_reaches_the_frontend_payload(self):
        facts = FactStore()
        fact = facts.register(
            99.0, "ERKANNT",
            FactSource(tool="documents.beleg_fields", file="scan.pdf", page=3,
                       bbox=(10.0, 20.0, 30.0, 40.0), confidence=0.87),
        )
        payload = fact.as_dict()["source"]
        self.assertEqual(3, payload["page"])
        self.assertEqual([10.0, 20.0, 30.0, 40.0], list(payload["bbox"]))
        self.assertAlmostEqual(0.87, payload["confidence"])

    def test_existing_spreadsheet_sources_are_unchanged(self):
        payload = FactSource(tool="spreadsheet.query", cells=("E2",)).as_dict()
        self.assertEqual(0, payload["page"])
        self.assertEqual([], list(payload["bbox"]))
        self.assertEqual(0.0, payload["confidence"])


class TestStore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "localki.sqlite3"
        from app.core import central_db

        central_db.run_migrations(self.db, app_build="test")
        self._patch = mock.patch.object(store, "db_path", return_value=self.db)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def test_fields_round_trip_with_their_provenance(self):
        found = [
            BelegField("brutto", "2.796,50", 2796.50, 1, (10.0, 20.0, 30.0, 40.0), 0.93,
                       "label:gesamtbetrag+betrag-rechts"),
        ]
        store.save_document("muster-gmbh", "scan.pdf", "C:/Eingelesen/scan.pdf", [], found)
        rows = store.read_fields("muster-gmbh", "scan.pdf")
        self.assertEqual(1, len(rows))
        self.assertEqual("brutto", rows[0]["name"])
        self.assertEqual(2796.50, rows[0]["value_num"])
        self.assertEqual([10.0, 20.0, 30.0, 40.0], rows[0]["bbox"])
        self.assertEqual("label:gesamtbetrag+betrag-rechts", rows[0]["rule"])

    def test_another_mandant_sees_nothing(self):
        found = [BelegField("brutto", "1,00", 1.0, 1, (0.0, 0.0, 1.0, 1.0), 0.9, "r")]
        store.save_document("muster-gmbh", "scan.pdf", "x", [], found)
        self.assertEqual([], store.read_fields("schmidt-gmbh", "scan.pdf"))

    def test_reingesting_replaces_rather_than_duplicates(self):
        found = [BelegField("brutto", "1,00", 1.0, 1, (0.0, 0.0, 1.0, 1.0), 0.9, "r")]
        store.save_document("muster-gmbh", "scan.pdf", "x", [], found)
        store.save_document("muster-gmbh", "scan.pdf", "x", [], found)
        self.assertEqual(1, len(store.read_fields("muster-gmbh", "scan.pdf")))


class TestOcrTablesAreLlmBlocked(unittest.TestCase):
    def test_the_engine_may_not_select_from_them(self):
        from engines.spreadsheet.query import DISALLOWED_TABLES

        self.assertIn("ocr_pages", DISALLOWED_TABLES)
        self.assertIn("ocr_fields", DISALLOWED_TABLES)


if __name__ == "__main__":
    unittest.main()
