"""Spec 5.7a §6 — the things that must be true at the end.

A9 (no model in the package) lives in test_datev_no_model.py and A12 (the fast
suite plus the store guard) is the suite itself; neither is duplicated here.
"""
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.config import settings
from app.datev import export, profile, proposal, store, validate
from app.datev.buchung import Belegart
from app.learn.observations import SourceKind, record
from engines.spreadsheet.tests.test_learn_store import _StoreCase

FIXTURE = Path(__file__).parent / "fixtures" / "datev_header_v700.txt"
OFFICIAL_SAMPLE = (Path(__file__).parent / "fixtures"
                   / "datev_official_EXTF_Buchungsstapel.csv")
SEP = chr(13) + chr(10)


class _AcceptanceCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self._patch_path(profile, "db_path")
        self._patch_path(store, "db_path")
        self.out = TemporaryDirectory()
        self.addCleanup(self.out.cleanup)
        self.export_dir = Path(self.out.name)

    def with_profile(self, **over):
        fields = dict(beraternummer="1001", mandantennummer="456",
                      wirtschaftsjahr_beginn="20260101", sachkontenlaenge=4,
                      kontenrahmen="SKR03", waehrung="EUR")
        fields.update(over)
        profile.save("muster-gmbh", **fields)

    def learn(self, scope, value, times=40, vendor="Telekom Deutschland GmbH"):
        for i in range(times):
            record("muster-gmbh", scope, vendor, value, SourceKind.HISTORIE,
                   f"{vendor}-{scope}-{value}-{i}")

    def learn_all(self, times=40, vendor="Telekom Deutschland GmbH"):
        self.learn("buchung.konto", "6815", times, vendor)
        self.learn("buchung.gegenkonto", "70000", times, vendor)
        self.learn("buchung.bu_schluessel", "9", times, vendor)

    def beleg(self, **over):
        fields = dict(document_id="doc-1", lieferant="Telekom Deutschland GmbH",
                      brutto=Decimal("1234.56"), belegdatum="21.02.2026",
                      rechnungsnummer="RE-2026-0001")
        fields.update(over)
        return proposal.Beleg(**fields)

    def run_it(self, *belege):
        return export.run("muster-gmbh", Belegart.EINGANG, "20260201", "20260228",
                          list(belege) or [self.beleg()], self.export_dir)

    def csvs(self):
        return sorted(self.export_dir.glob("*.csv"))

    def lines(self, result):
        """Always via read_bytes: read_text eats the CR on Windows."""
        return result.pfad.read_bytes().decode("cp1252").strip().split(SEP)

    def rows(self, result):
        return [line.split(";") for line in self.lines(result)]


class TestA1TheProfileGate(_AcceptanceCase):
    def test_a_profile_that_was_never_filled_in_refuses_and_writes_nothing(self):
        self.learn_all()
        with self.assertRaises(profile.ProfileIncompleteError) as caught:
            self.run_it()
        self.assertIn("DATEV-Einstellungen", str(caught.exception))
        self.assertEqual([], self.csvs())

    def test_a_missing_beraternummer_is_refused_at_the_point_of_entry(self):
        with self.assertRaises(profile.ProfileIncompleteError) as caught:
            self.with_profile(beraternummer="")
        self.assertIn("Beraternummer", str(caught.exception))


class TestA2AndA3TheLearnedValues(_AcceptanceCase):
    def test_forty_observations_export_a_row_carrying_that_konto(self):
        self.with_profile()
        self.learn_all()
        result = self.run_it()
        self.assertEqual(1, result.zeilen)
        row = self.rows(result)[2]
        self.assertEqual("6815", row[6])
        self.assertEqual("70000", row[7])

    def test_two_observations_export_nothing_and_say_how_many_there_are(self):
        self.with_profile()
        self.learn_all(times=2)
        result = self.run_it()
        self.assertEqual(0, result.zeilen)
        self.assertIn("erst 2", result.bericht_de)
        self.assertEqual([], self.csvs())

    def test_a_known_konto_with_an_unknown_gegenkonto_exports_nothing(self):
        self.with_profile()
        self.learn("buchung.konto", "6815")
        self.learn("buchung.bu_schluessel", "9")
        result = self.run_it()
        self.assertEqual(0, result.zeilen)
        self.assertIn("Gegenkonto", result.bericht_de)

    def test_two_competing_konten_name_both_and_export_nothing(self):
        self.with_profile()
        self.learn("buchung.konto", "6815", times=20)
        self.learn("buchung.konto", "6805", times=20)
        self.learn("buchung.gegenkonto", "70000")
        self.learn("buchung.bu_schluessel", "9")
        result = self.run_it()
        self.assertEqual(0, result.zeilen)
        self.assertIn("6815", result.bericht_de)
        self.assertIn("6805", result.bericht_de)


class TestA4NoUnverifiedFigure(_AcceptanceCase):
    def test_an_unrecognised_betrag_never_reaches_a_datev_file(self):
        self.with_profile()
        self.learn_all()
        result = self.run_it(self.beleg(brutto=None))
        self.assertEqual(0, result.zeilen)
        self.assertEqual([], self.csvs())
        self.assertIn("Betrag", result.bericht_de)


class TestA5AndA6TheBytes(_AcceptanceCase):
    @unittest.skipUnless(FIXTURE.exists(), "DATEV's sample files are not shipped here; see the README")
    def test_the_written_file_round_trips_as_cp1252_with_31_and_125_fields(self):
        self.with_profile()
        self.learn_all()
        raw = self.run_it().pfad.read_bytes()
        lines = raw.decode("cp1252").strip().split("\r\n")
        self.assertEqual(31, len(lines[0].split(";")))
        self.assertTrue(all(len(line.split(";")) == 125 for line in lines[1:]))
        self.assertEqual(FIXTURE.read_text(encoding="cp1252").strip(), lines[1])

    def test_the_amount_is_positive_with_direction_only_in_soll_haben(self):
        self.with_profile()
        self.learn_all()
        row = self.rows(self.run_it())[2]
        self.assertEqual("1234,56", row[0])
        self.assertNotIn("-", row[0])
        self.assertEqual('"S"', row[1])


class TestA7Encoding(_AcceptanceCase):
    def test_an_unencodable_character_refuses_and_writes_no_file(self):
        self.with_profile()
        self.learn_all(vendor="Đurđević GmbH")
        with self.assertRaises(validate.ExportRefused):
            self.run_it(self.beleg(lieferant="Đurđević GmbH"))
        self.assertEqual([], self.csvs())


class TestA8Festschreibung(_AcceptanceCase):
    def test_festschreibung_is_zero_in_the_written_header(self):
        self.with_profile()
        self.learn_all()
        head = self.run_it().pfad.read_text(encoding="cp1252").split("\r\n")[0]
        self.assertEqual("0", head.split(";")[20])


class TestA10NeverOverwrite(_AcceptanceCase):
    def test_two_exports_produce_two_files_and_the_first_is_untouched(self):
        self.with_profile()
        self.learn_all()
        first = self.run_it()
        before = first.pfad.read_bytes()
        second = self.run_it()
        self.assertNotEqual(first.pfad, second.pfad)
        self.assertEqual(before, first.pfad.read_bytes())
        self.assertEqual(2, len(self.csvs()))


class TestA11TheRealValidator(_AcceptanceCase):
    """What is and is not proven about the format, stated rather than implied.

    The original A11 assumed DATEV's Pruefprogramm was a command-line tool
    behind a paywall. Both halves were wrong: it is a **free public download**
    (developer.datev.de -> DATEV-Format -> Tools, no login), and it is a
    **Windows GUI application** (PE subsystem 2), so it cannot return an exit
    code to a test. There is no version of this criterion that runs headlessly.

    What replaced it is stronger than a transcription check anyway: the column
    row is now pinned byte-for-byte to DATEV's own published Musterdatei, and
    the field rules come from the Pruefprogramm's own machine-readable
    Format_Buchungsstapel.xml. Both live in fixtures/.
    """

    @unittest.skipUnless(OFFICIAL_SAMPLE.exists(), "DATEV's sample files are not shipped here; see the README")
    def test_our_output_matches_datevs_own_file_where_the_two_can_be_compared(self):
        self.with_profile()
        self.learn_all()
        ours = self.lines(self.run_it())
        official = (OFFICIAL_SAMPLE.read_bytes().decode("utf-8").strip()
                    .split("\r\n"))
        self.assertEqual(official[1], ours[1])                     # column row
        self.assertEqual(len(official[0].split(";")), len(ours[0].split(";")))
        self.assertEqual(len(official[2].split(";")), len(ours[2].split(";")))
        # DATEV writes 0 into Festschreibung; so must we, or her review is skipped.
        self.assertEqual("0", official[2].split(";")[113])
        self.assertEqual("0", ours[2].split(";")[113])

    def test_the_manual_verification_step_is_recorded_and_still_outstanding(self):
        """A GUI check a human must do once. Kept visible instead of pretended.

        Open the Pruefprogramm, load an exported Buchungsstapel, confirm it
        reports no errors, and note the date in docs/DATEV_FORMAT_NOTES.md.
        Setting RAG_DATEV_VALIDATOR_PATH marks that the tool is on the machine;
        it does not and cannot mean the check was run.
        """
        validator = getattr(settings, "datev_validator_path", None)
        if not validator or not Path(validator).is_file():
            self.skipTest(
                "OFFEN: DATEV's Pruefprogramm is not on this machine. It is a "
                "free public download (developer.datev.de -> DATEV-Format -> "
                "Tools) but a GUI application, so this one check stays MANUAL. "
                "The format is otherwise pinned to DATEV's own Musterdatei."
            )
        self.assertTrue(Path(validator).is_file())


class TestTheWholeChain(_AcceptanceCase):
    def test_a_mixed_batch_exports_what_it_can_and_names_what_it_cannot(self):
        self.with_profile()
        self.learn_all()
        self.learn_all(vendor="Stadtwerke München GmbH")
        result = self.run_it(
            self.beleg(),
            self.beleg(document_id="doc-2", lieferant="Stadtwerke München GmbH"),
            self.beleg(document_id="doc-3", lieferant="Unbekannt GmbH"),
            self.beleg(document_id="doc-4", brutto=None),
            self.beleg(document_id="doc-5", belegdatum="21.02.2025"),
        )
        self.assertEqual(2, result.zeilen)
        self.assertEqual(3, result.ausgeschlossen)
        for document_id in ("doc-3", "doc-4", "doc-5"):
            self.assertIn(document_id, result.bericht_de)
        validate.check(result.pfad.read_bytes(), profile.load("muster-gmbh"))
        logged, = store.list_exports("muster-gmbh")
        self.assertEqual(2, logged["zeilen"])
        self.assertEqual(3, logged["ausgeschlossen"])
