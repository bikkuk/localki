"""The routes: confirmation is the only live write, and nothing is deleted."""
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.knowledge import router
from app.learn import preferences, store
from app.learn.observations import SourceKind, record
from engines.spreadsheet.tests.test_learn_store import _StoreCase


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return TestClient(app)


class _RouteCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self.client = _client()


class TestConfirm(_RouteCase):
    def test_confirming_writes_exactly_one_bestaetigt_observation(self):
        response = self.client.post(
            "/api/knowledge/projects/muster-gmbh/learn/confirm",
            json={"scope": "buchung.konto", "key_raw": "Telekom Deutschland GmbH",
                  "value": "6805", "source_ref": "vorschlag-7"},
        )
        self.assertEqual(200, response.status_code)
        rows = store.read_observations("muster-gmbh", "buchung.konto", "telekom deutschland")
        self.assertEqual(1, len(rows))
        self.assertEqual("BESTAETIGT", rows[0]["source_kind"])

    def test_an_unknown_scope_is_a_german_400(self):
        response = self.client.post(
            "/api/knowledge/projects/muster-gmbh/learn/confirm",
            json={"scope": "erfunden", "key_raw": "Telekom GmbH", "value": "6805"},
        )
        self.assertEqual(400, response.status_code)
        self.assertIn("Lernbereich", response.json()["detail"])

    def test_an_empty_value_is_refused(self):
        response = self.client.post(
            "/api/knowledge/projects/muster-gmbh/learn/confirm",
            json={"key_raw": "Telekom GmbH", "value": "  "},
        )
        self.assertEqual(400, response.status_code)
        self.assertEqual(0, store.count_observations("muster-gmbh"))


class TestLookup(_RouteCase):
    def test_it_reports_the_count_and_never_invents_one(self):
        for i in range(4):
            record("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH", "6805",
                   SourceKind.HISTORIE, f"RE-{i}",
                   observed_at=f"2026-03-0{i + 1}T00:00:00+00:00")
        body = self.client.get(
            "/api/knowledge/projects/muster-gmbh/learn/lookup",
            params={"key_raw": "TELEKOM DEUTSCHLAND GMBH"},
        ).json()
        self.assertEqual("EINDEUTIG", body["outcome"])
        self.assertTrue(body["is_proposal"])
        self.assertEqual("6805", body["value"])
        self.assertEqual(4, body["n"])
        self.assertEqual([], body["competing"])

    def test_an_unknown_vendor_reports_no_proposal_and_no_value(self):
        body = self.client.get(
            "/api/knowledge/projects/muster-gmbh/learn/lookup",
            params={"key_raw": "Unbekannt GmbH"},
        ).json()
        self.assertEqual("KEIN_TREFFER", body["outcome"])
        self.assertFalse(body["is_proposal"])
        self.assertEqual("", body["value"])
        self.assertEqual(0, body["n"])


class TestPreferences(_RouteCase):
    def test_listing_and_deactivating_keeps_the_row(self):
        preferences.record_from_correction("muster-gmbh", "Antworten kurz halten.",
                                           "", "k", 1)
        listed = self.client.get(
            "/api/knowledge/projects/muster-gmbh/learn/preferences").json()
        self.assertEqual(1, len(listed))

        pref_id = listed[0]["id"]
        response = self.client.post(
            f"/api/knowledge/projects/muster-gmbh/learn/preferences/{pref_id}/deactivate")
        self.assertEqual(200, response.status_code)
        self.assertEqual([], self.client.get(
            "/api/knowledge/projects/muster-gmbh/learn/preferences").json())
        self.assertEqual(1, len(store.read_preferences("muster-gmbh", active_only=False)))

    def test_deactivating_twice_is_a_404_not_a_silent_success(self):
        pref_id = preferences.record_from_correction(
            "muster-gmbh", "Antworten kurz halten.", "", "k", 1)
        url = f"/api/knowledge/projects/muster-gmbh/learn/preferences/{pref_id}/deactivate"
        self.client.post(url)
        self.assertEqual(404, self.client.post(url).status_code)

    def test_another_mandant_sees_nothing(self):
        preferences.record_from_correction("muster-gmbh", "Antworten kurz halten.",
                                           "", "k", 1)
        self.assertEqual([], self.client.get(
            "/api/knowledge/projects/andere-gmbh/learn/preferences").json())


if __name__ == "__main__":
    unittest.main()
