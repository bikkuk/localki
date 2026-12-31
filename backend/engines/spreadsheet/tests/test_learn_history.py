"""The importer: idempotent, and it refuses a batch rather than half-importing one."""
import unittest
from pathlib import Path

from app.learn import history, patterns, store
from engines.spreadsheet.tests.test_learn_store import _StoreCase

_GOOD = """lieferant;konto;bu_schluessel;beleg_datum;beleg_nr
Telekom Deutschland GmbH;6805;9;2026-03-14;RE-2026-0041
TELEKOM DEUTSCHLAND GMBH;6805;9;14.03.2026;RE-2026-0042
Telekom Deutschland G.m.b.H.;6805;;2026-03-16;RE-2026-0043
Stadtwerke München GmbH;6320;;2026-03-17;RE-2026-0044
"""


class _HistoryCase(_StoreCase):
    def write(self, text, name="buchungen.csv"):
        path = Path(self._tmp.name) / name
        path.write_text(text, encoding="utf-8")
        return path


class TestAGoodFile(_HistoryCase):
    def test_it_counts_three_spellings_as_one_vendor(self):
        report = history.import_csv("muster-gmbh", self.write(_GOOD), "2026-Q1")
        self.assertEqual(4, report.rows_read)
        # 3 Telekom Konten + 2 BU-Schluessel + 1 Stadtwerke Konto
        self.assertEqual(6, report.observations_written)
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.EINDEUTIG, result.outcome)
        self.assertEqual("6805", result.pattern.value)
        self.assertEqual(3, result.pattern.n)
        self.assertIn("16.03.2026", result.text_de)

    def test_both_date_spellings_are_accepted(self):
        history.import_csv("muster-gmbh", self.write(_GOOD), "2026-Q1")
        rows = store.read_observations("muster-gmbh", "buchung.konto", "telekom deutschland")
        self.assertEqual(["2026-03-14T00:00:00+00:00", "2026-03-14T00:00:00+00:00",
                          "2026-03-16T00:00:00+00:00"],
                         [r["observed_at"] for r in rows])

    def test_an_umlaut_vendor_survives_the_round_trip(self):
        history.import_csv("muster-gmbh", self.write(_GOOD), "2026-Q1")
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Stadtwerke Muenchen GmbH")
        self.assertEqual(patterns.ZU_WENIG, result.outcome)   # only one so far
        self.assertIn("erst 1", result.text_de)

    def test_reimporting_the_same_batch_changes_no_count(self):
        path = self.write(_GOOD)
        history.import_csv("muster-gmbh", path, "2026-Q1")
        before = store.count_observations("muster-gmbh")
        again = history.import_csv("muster-gmbh", path, "2026-Q1")
        self.assertEqual(before, store.count_observations("muster-gmbh"))
        self.assertEqual(6, again.already_present)
        self.assertEqual(0, again.observations_written)

    def test_a_different_batch_id_counts_again_because_it_is_a_different_file(self):
        path = self.write(_GOOD)
        history.import_csv("muster-gmbh", path, "2026-Q1")
        history.import_csv("muster-gmbh", path, "2026-Q2")
        self.assertEqual(12, store.count_observations("muster-gmbh"))


class TestARefusedFile(_HistoryCase):
    def assert_refuses(self, text, needle):
        with self.assertRaises(history.HistoryImportError) as caught:
            history.import_csv("muster-gmbh", self.write(text), "kaputt")
        self.assertIn(needle, str(caught.exception))
        # Nothing at all was stored — that is the point of the refusal.
        self.assertEqual(0, store.count_observations("muster-gmbh"))

    def test_a_missing_konto_refuses_the_whole_batch_naming_the_line(self):
        self.assert_refuses(
            "lieferant;konto;bu_schluessel;beleg_datum;beleg_nr\n"
            "Telekom Deutschland GmbH;6805;9;2026-03-14;RE-1\n"
            "Vodafone GmbH;;;2026-03-15;RE-2\n",
            "Zeile 3",
        )

    def test_a_bad_date_refuses_the_whole_batch(self):
        self.assert_refuses(
            "lieferant;konto;beleg_datum;beleg_nr\n"
            "Telekom Deutschland GmbH;6805;2026-03-14;RE-1\n"
            "Vodafone GmbH;6805;14/03/2026;RE-2\n",
            "TT.MM.JJJJ",
        )

    def test_a_date_that_does_not_exist_refuses(self):
        self.assert_refuses(
            "lieferant;konto;beleg_datum;beleg_nr\n"
            "Telekom Deutschland GmbH;6805;2026-02-30;RE-1\n",
            "gibt es nicht",
        )

    def test_a_missing_beleg_nr_refuses_because_reimport_could_not_be_detected(self):
        self.assert_refuses(
            "lieferant;konto;beleg_datum;beleg_nr\n"
            "Telekom Deutschland GmbH;6805;2026-03-14;\n",
            "Belegnummer",
        )

    def test_a_missing_required_column_refuses(self):
        self.assert_refuses("konto;beleg_datum\n6805;2026-03-14\n", "lieferant")

    def test_a_file_with_no_learnable_column_refuses(self):
        self.assert_refuses("lieferant;beleg_datum;beleg_nr\nTelekom;2026-03-14;RE-1\n",
                            "keine lernbare Spalte")

    def test_an_empty_batch_id_refuses(self):
        with self.assertRaises(history.HistoryImportError):
            history.import_csv("muster-gmbh", self.write(_GOOD), "  ")

    def test_a_missing_file_refuses(self):
        with self.assertRaises(history.HistoryImportError):
            history.import_csv("muster-gmbh", Path(self._tmp.name) / "gibtsnicht.csv", "b")


if __name__ == "__main__":
    unittest.main()


_WITH_GEGENKONTO = """lieferant;konto;gegenkonto;bu_schluessel;beleg_datum;beleg_nr
Telekom Deutschland GmbH;6805;70000;9;2026-03-14;RE-2026-0041
TELEKOM DEUTSCHLAND GMBH;6805;70000;9;14.03.2026;RE-2026-0042
Telekom Deutschland G.m.b.H.;6805;70000;9;2026-03-16;RE-2026-0043
"""


class TestGegenkonto(_HistoryCase):
    """5.7a D4 — a DATEV row needs a Gegenkonto, so history has to carry one."""

    def test_the_importer_learns_the_gegenkonto_column_too(self):
        history.import_csv("muster-gmbh", self.write(_WITH_GEGENKONTO), "2026-Q1")
        result = patterns.lookup("muster-gmbh", "buchung.gegenkonto",
                                 "Telekom Deutschland GmbH")
        self.assertEqual(patterns.EINDEUTIG, result.outcome)
        self.assertEqual("70000", result.pattern.value)
        self.assertEqual(3, result.pattern.n)

    def test_a_file_without_the_column_still_imports_and_learns_no_gegenkonto(self):
        """The column is optional: an older export must not start refusing."""
        history.import_csv("muster-gmbh", self.write(_GOOD), "2026-Q1")
        result = patterns.lookup("muster-gmbh", "buchung.gegenkonto",
                                 "Telekom Deutschland GmbH")
        self.assertEqual(patterns.KEIN_TREFFER, result.outcome)
