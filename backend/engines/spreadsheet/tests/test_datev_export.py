"""Two exports produce two files, and the report names every dropped Beleg."""
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from app.datev import export, profile, proposal, store, validate
from app.datev.buchung import Belegart
from app.learn.observations import SourceKind, record
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class _ExportCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self._patch_path(profile, "db_path")
        self._patch_path(store, "db_path")
        self.out = TemporaryDirectory()
        self.addCleanup(self.out.cleanup)
        self.export_dir = Path(self.out.name)

    def with_profile(self, project_id="muster-gmbh", **over):
        fields = dict(beraternummer="1001", mandantennummer="456",
                      wirtschaftsjahr_beginn="20260101", sachkontenlaenge=4,
                      kontenrahmen="SKR03", waehrung="EUR")
        fields.update(over)
        profile.save(project_id, **fields)

    def learn_all(self, vendor="Telekom Deutschland GmbH", times=40):
        for scope, value in (("buchung.konto", "6815"),
                             ("buchung.gegenkonto", "70000"),
                             ("buchung.bu_schluessel", "9")):
            for i in range(times):
                record("muster-gmbh", scope, vendor, value, SourceKind.HISTORIE,
                       f"{vendor}-{scope}-{i}")

    def beleg(self, **over):
        fields = dict(document_id="doc-1", lieferant="Telekom Deutschland GmbH",
                      brutto=Decimal("1234.56"), belegdatum="21.02.2026",
                      rechnungsnummer="RE-1")
        fields.update(over)
        return proposal.Beleg(**fields)

    def run_it(self, *belege, project_id="muster-gmbh"):
        return export.run(project_id, Belegart.EINGANG, "20260201", "20260228",
                          list(belege) or [self.beleg()], self.export_dir)

    def csvs(self):
        return sorted(self.export_dir.glob("*.csv"))


class TestAGoodExport(_ExportCase):
    def test_it_writes_a_file_and_logs_the_export(self):
        self.with_profile()
        self.learn_all()
        result = self.run_it()
        self.assertTrue(result.pfad.is_file())
        self.assertEqual(1, result.zeilen)
        logged, = store.list_exports("muster-gmbh")
        self.assertEqual(result.pfad.name, logged["file_name"])
        self.assertEqual(1, logged["zeilen"])
        self.assertEqual(0, logged["ausgeschlossen"])

    def test_a_second_run_never_touches_the_first_file(self):
        self.with_profile()
        self.learn_all()
        first = self.run_it()
        before = first.pfad.read_bytes()
        second = self.run_it()
        self.assertNotEqual(first.pfad, second.pfad)
        self.assertEqual(before, first.pfad.read_bytes())
        self.assertEqual(2, len(self.csvs()))

    def test_the_report_says_what_went_out_and_that_nothing_was_dropped(self):
        self.with_profile()
        self.learn_all()
        result = self.run_it()
        self.assertIn("1 Buchung", result.bericht_de)
        self.assertIn("nichts ausgelassen", result.bericht_de)


class TestWhatIsLeftOut(_ExportCase):
    def test_the_report_names_every_excluded_beleg_and_its_reason(self):
        self.with_profile()
        self.learn_all()
        result = self.run_it(self.beleg(),
                             self.beleg(document_id="doc-2", lieferant="Unbekannt GmbH"))
        self.assertEqual(1, result.zeilen)
        self.assertEqual(1, result.ausgeschlossen)
        self.assertIn("doc-2", result.bericht_de)
        self.assertIn("Unbekannt GmbH", result.bericht_de)
        self.assertIn("NICHT exportiert", result.bericht_de)

    def test_an_export_with_no_complete_booking_writes_no_file_at_all(self):
        self.with_profile()
        result = self.run_it()
        self.assertIsNone(result.pfad)
        self.assertEqual([], self.csvs())
        self.assertIn("keine einzige", result.bericht_de)

    def test_nothing_is_logged_when_nothing_was_written(self):
        self.with_profile()
        self.run_it()
        self.assertEqual([], store.list_exports("muster-gmbh"))


class TestRefusals(_ExportCase):
    def test_without_a_profile_it_refuses_before_touching_the_disk(self):
        self.learn_all()
        with self.assertRaises(profile.ProfileIncompleteError):
            self.run_it(project_id="ohne-profil")
        self.assertEqual([], self.csvs())

    def test_an_unencodable_vendor_name_aborts_before_a_file_exists(self):
        self.with_profile()
        self.learn_all(vendor="Đurđević GmbH")
        with self.assertRaises(validate.ExportRefused):
            self.run_it(self.beleg(lieferant="Đurđević GmbH"))
        self.assertEqual([], self.csvs())
        self.assertEqual([], store.list_exports("muster-gmbh"))
