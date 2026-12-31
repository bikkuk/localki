"""The DATEV routes: the profile is a form, the export is a refusal or a file."""
import tempfile
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.knowledge import router
from app.datev import profile, store
from app.learn.observations import SourceKind, record
from app.ocr import store as ocr_store
from app.ocr.document import OcrPage
from app.ocr.fields import BelegField
from engines.spreadsheet.tests.test_learn_store import _StoreCase


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return TestClient(app)


class _RouteCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self._patch_path(profile, "db_path")
        self._patch_path(store, "db_path")
        self._patch_path(ocr_store, "db_path")
        self.client = _client()
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        patch = mock.patch("app.core.config.settings.app_home", Path(self.home.name))
        patch.start()
        self.addCleanup(patch.stop)

    def profile_payload(self, **over):
        payload = dict(beraternummer="1001", mandantennummer="456",
                       wirtschaftsjahr_beginn="20260101", sachkontenlaenge=4,
                       kontenrahmen="SKR03", waehrung="EUR")
        payload.update(over)
        return payload

    def save_profile(self, **over):
        return self.client.post("/api/knowledge/projects/muster-gmbh/datev/profile",
                                json=self.profile_payload(**over))

    def store_beleg(self, document_id="doc-1"):
        page = OcrPage(page_no=1, width=1240, height=1754, text="Rechnung",
                       mean_confidence=0.97)
        found = [
            BelegField("lieferant", "Telekom Deutschland GmbH", None, 1,
                       (0.0, 0.0, 10.0, 10.0), 0.99, "test"),
            BelegField("brutto", "1.234,56", 1234.56, 1, (0.0, 0.0, 10.0, 10.0),
                       0.99, "test"),
            BelegField("belegdatum", "21.02.2026", None, 1, (0.0, 0.0, 10.0, 10.0),
                       0.99, "test"),
            BelegField("rechnungsnummer", "RE-1", None, 1, (0.0, 0.0, 10.0, 10.0),
                       0.99, "test"),
        ]
        ocr_store.save_document("muster-gmbh", document_id, f"{document_id}.pdf",
                                [page], found)

    def learn_all(self, vendor="Telekom Deutschland GmbH", times=40):
        for scope, value in (("buchung.konto", "6815"),
                             ("buchung.gegenkonto", "70000"),
                             ("buchung.bu_schluessel", "9")):
            for i in range(times):
                record("muster-gmbh", scope, vendor, value, SourceKind.HISTORIE,
                       f"{scope}-{i}")

    def export(self, **over):
        payload = dict(belegart="EINGANG", von="20260201", bis="20260228")
        payload.update(over)
        return self.client.post("/api/knowledge/projects/muster-gmbh/datev/export",
                                json=payload)


class TestTheProfileRoute(_RouteCase):
    def test_an_unset_profile_is_a_normal_answer_not_a_404(self):
        response = self.client.get("/api/knowledge/projects/muster-gmbh/datev/profile")
        self.assertEqual(200, response.status_code)
        self.assertFalse(response.json()["vollstaendig"])
        self.assertIn("DATEV-Einstellungen", response.json()["hinweis_de"])

    def test_a_complete_profile_saves_and_reads_back(self):
        self.assertEqual(200, self.save_profile().status_code)
        body = self.client.get(
            "/api/knowledge/projects/muster-gmbh/datev/profile").json()
        self.assertTrue(body["vollstaendig"])
        self.assertEqual("1001", body["beraternummer"])
        self.assertEqual("SKR03", body["kontenrahmen"])

    def test_an_invalid_kontenrahmen_is_a_german_400(self):
        response = self.save_profile(kontenrahmen="SKR99")
        self.assertEqual(400, response.status_code)
        self.assertIn("SKR03", response.json()["detail"])


class TestTheExportRoute(_RouteCase):
    def test_without_a_profile_the_export_is_a_german_400(self):
        response = self.export()
        self.assertEqual(400, response.status_code)
        self.assertIn("DATEV-Einstellungen", response.json()["detail"])

    def test_a_complete_run_writes_under_the_mandant_and_reports(self):
        self.save_profile()
        self.store_beleg()
        self.learn_all()
        body = self.export().json()
        self.assertEqual(1, body["zeilen"])
        self.assertEqual(0, body["ausgeschlossen"])
        written = (Path(self.home.name) / "Mandanten" / "muster-gmbh" / "Export"
                   / body["datei"])
        self.assertTrue(written.is_file())

    def test_a_beleg_without_a_learned_konto_yields_no_file_and_a_reason(self):
        self.save_profile()
        self.store_beleg()
        body = self.export().json()
        self.assertIsNone(body["datei"])
        self.assertEqual(1, body["ausgeschlossen"])
        self.assertIn("doc-1", body["bericht_de"])

    def test_an_unknown_belegart_is_a_400_rather_than_a_silent_direction(self):
        self.save_profile()
        self.store_beleg()
        self.learn_all()
        self.assertEqual(400, self.export(belegart="STORNO").status_code)

    def test_the_export_log_is_readable(self):
        self.save_profile()
        self.store_beleg()
        self.learn_all()
        self.export()
        rows = self.client.get(
            "/api/knowledge/projects/muster-gmbh/datev/exports").json()
        self.assertEqual(1, len(rows))
        self.assertEqual(1, rows[0]["zeilen"])


class TestTheBelegeRoute(_RouteCase):
    """What the review screen needs before she can confirm anything.

    The recognised fields existed only behind a model-callable harness tool, so
    the UI had no way to show her a Beleg at all. This is the same data, read
    directly, with the learned proposal for each Beleg attached — never a
    figure the model produced.
    """

    def url(self, von="20260201", bis="20260228"):
        return (f"/api/knowledge/projects/muster-gmbh/datev/belege"
                f"?von={von}&bis={bis}")

    def test_a_stored_beleg_comes_back_with_its_recognised_fields(self):
        self.store_beleg()
        body = self.client.get(self.url()).json()
        beleg, = body["belege"]
        self.assertEqual("doc-1", beleg["document_id"])
        self.assertEqual("Telekom Deutschland GmbH", beleg["lieferant"])
        self.assertEqual("1.234,56", beleg["brutto_text"])
        self.assertEqual("21.02.2026", beleg["belegdatum"])
        self.assertEqual(1, beleg["felder"][0]["page_no"])
        self.assertEqual(4, len(beleg["felder"]))

    def test_each_beleg_carries_the_learned_proposal_and_its_count(self):
        self.store_beleg()
        self.learn_all()
        beleg, = self.client.get(self.url()).json()["belege"]
        konto = beleg["vorschlaege"]["buchung.konto"]
        self.assertEqual("6815", konto["value"])
        self.assertEqual(40, konto["n"])
        self.assertEqual("EINDEUTIG", konto["outcome"])

    def test_a_beleg_nothing_was_learned_for_says_so_rather_than_guessing(self):
        self.store_beleg()
        beleg, = self.client.get(self.url()).json()["belege"]
        self.assertNotEqual("EINDEUTIG",
                            beleg["vorschlaege"]["buchung.konto"]["outcome"])
        self.assertEqual("", beleg["vorschlaege"]["buchung.konto"]["value"])

    def test_it_says_which_belege_the_export_would_exclude_and_why_in_german(self):
        """The screen must show the exclusion BEFORE she presses export."""
        self.store_beleg()
        self.learn_all()
        beleg, = self.client.get(self.url(von="20260301", bis="20260331"))\
            .json()["belege"]
        self.assertFalse(beleg["exportierbar"])
        self.assertIn("Zeitraum", beleg["grund_de"])

    def test_a_complete_beleg_in_period_is_marked_exportable(self):
        self.store_beleg()
        self.learn_all()
        beleg, = self.client.get(self.url()).json()["belege"]
        self.assertTrue(beleg["exportierbar"])
        self.assertEqual("", beleg["grund_de"])

    def test_the_route_needs_no_profile_so_the_screen_works_before_setup(self):
        """She fills the profile on this screen — it cannot be a precondition."""
        self.store_beleg()
        self.assertEqual(200, self.client.get(self.url()).status_code)


class TestPerBelegSelection(_RouteCase):
    """One Belegart applied to every ready Beleg was a wrong-direction booking.

    ``collect_belege`` returns every stored document, and S/H comes from the
    single Belegart chosen for the batch. Mix an incoming and an outgoing
    invoice in one Mandant and an EINGANG export books the outgoing one as a
    debit. There is no direction field in the corpus to filter on, so the
    choice has to be the user's — the panel used to warn about this and could not
    prevent it.
    """

    def _two_belege(self):
        self.save_profile()
        self.store_beleg("doc-1")
        self.store_beleg("doc-2")
        self.learn_all()

    def test_only_the_selected_beleg_is_booked(self):
        self._two_belege()
        body = self.export(document_ids=["doc-1"]).json()
        self.assertEqual(1, body["zeilen"])

    def test_omitting_the_selection_still_takes_everything(self):
        # Backward compatible on purpose: the parameter narrows a batch, it
        # does not become a new way for the export to refuse.
        self._two_belege()
        self.assertEqual(2, self.export().json()["zeilen"])

    def test_an_empty_selection_is_a_german_400_not_an_empty_file(self):
        self._two_belege()
        response = self.export(document_ids=[])
        self.assertEqual(400, response.status_code)
        self.assertIn("kein Beleg", response.json()["detail"])

    def test_an_unknown_document_id_is_refused_rather_than_ignored(self):
        # A stale id from a reloaded screen would otherwise shrink the batch
        # silently, and a booking that is simply absent is the hardest kind
        # of error for her to notice.
        self._two_belege()
        response = self.export(document_ids=["doc-1", "doc-fehlt"])
        self.assertEqual(400, response.status_code)
        self.assertIn("doc-fehlt", response.json()["detail"])
