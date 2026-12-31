"""Migration 5 and the rows over it — per Mandant, idempotent by batch, never deleted."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core import central_db
from app.learn import store


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "localki.sqlite3"
        central_db.run_migrations(self.db, app_build="test")
        # The resolved path, not settings.app_home (5.2's lesson).
        self._patches = []
        self._patch_path(store, "db_path")

    def _patch_path(self, module, name="db_path"):
        """Redirect one module's resolved DB path at the temp store.

        Every new module that resolves a path adds ANOTHER one of these, and
        forgetting it is how 5.5 leaked into the production DB twice. Subclasses
        call this in their own setUp for their own module.
        """
        patch = mock.patch.object(module, name, return_value=self.db)
        patch.start()
        self._patches.append(patch)

    def tearDown(self):
        for patch in reversed(self._patches):
            patch.stop()
        self._tmp.cleanup()

    def observe(self, project_id="muster-gmbh", key="telekom deutschland",
                value="6805", source_kind="HISTORIE", source_ref="RE-1",
                batch_id="", norm_version=1):
        return store.insert_observation(
            project_id, "buchung.konto", "Telekom Deutschland GmbH", key,
            norm_version, value, source_kind, source_ref, batch_id=batch_id,
        )


class TestMigration(_StoreCase):
    def test_it_is_recorded_and_idempotent(self):
        report = central_db.run_migrations(self.db, app_build="test")
        self.assertGreaterEqual(report.schema_version, 5)
        conn = sqlite3.connect(self.db)
        try:
            names = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            versions = [
                row[0] for row in conn.execute("SELECT version FROM schema_migrations")
            ]
        finally:
            conn.close()
        self.assertIn("learned_observations", names)
        self.assertIn("learned_preferences", names)
        self.assertEqual(1, versions.count(5), "migration 5 applied twice")

    def test_the_tables_are_strict(self):
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO learned_observations (project_id, scope, key_raw,"
                    " key_norm, norm_version, value, source_kind, source_ref, batch_id,"
                    " observed_at, created_at)"
                    " VALUES ('p', 's', 'k', 'k', 'nicht-zahl', 'v', 'HISTORIE', 'r', '', 't', 't')"
                )
        finally:
            conn.close()


class TestObservations(_StoreCase):
    def test_a_row_round_trips(self):
        self.observe()
        rows = store.read_observations("muster-gmbh", "buchung.konto", "telekom deutschland")
        self.assertEqual(1, len(rows))
        self.assertEqual("6805", rows[0]["value"])
        self.assertEqual("HISTORIE", rows[0]["source_kind"])
        self.assertEqual(1, rows[0]["norm_version"])

    def test_one_mandant_cannot_see_another(self):
        self.observe(project_id="muster-gmbh", value="6805")
        self.observe(project_id="andere-gmbh", value="6815")
        mine = store.read_observations("muster-gmbh", "buchung.konto", "telekom deutschland")
        theirs = store.read_observations("andere-gmbh", "buchung.konto", "telekom deutschland")
        self.assertEqual(["6805"], [r["value"] for r in mine])
        self.assertEqual(["6815"], [r["value"] for r in theirs])

    def test_a_repeated_import_row_is_rejected_by_the_batch_index(self):
        self.observe(batch_id="2026-Q1", source_ref="RE-0041")
        with self.assertRaises(sqlite3.IntegrityError):
            self.observe(batch_id="2026-Q1", source_ref="RE-0041")

    def test_live_observations_are_deliberately_outside_that_constraint(self):
        # Forty identical bookings must count as forty; collapsing them would
        # destroy the count the phase exists to produce.
        for _ in range(3):
            self.observe(batch_id="", source_ref="bestaetigt")
        rows = store.read_observations("muster-gmbh", "buchung.konto", "telekom deutschland")
        self.assertEqual(3, len(rows))

    def test_mixed_normaliser_versions_are_visible_to_the_caller(self):
        self.observe(norm_version=1, source_ref="a")
        self.observe(norm_version=0, source_ref="b")
        self.assertEqual([0, 1], store.distinct_norm_versions("muster-gmbh", "buchung.konto"))


class TestPreferences(_StoreCase):
    def test_insert_read_and_ordering_by_priority(self):
        store.insert_preference("muster-gmbh", "Antworten kurz halten.", "immer", "k1", 1)
        store.insert_preference("muster-gmbh", "Immer die Mandantennummer nennen.",
                                "berichte", "k2", 3)
        texts = [p["text_de"] for p in store.read_preferences("muster-gmbh")]
        self.assertEqual("Immer die Mandantennummer nennen.", texts[0])
        self.assertEqual(2, len(texts))

    def test_deactivating_hides_the_row_but_never_deletes_it(self):
        pref_id = store.insert_preference("muster-gmbh", "Keine Aufzaehlungen.", "", "k", 1)
        self.assertTrue(store.deactivate_preference("muster-gmbh", pref_id))
        self.assertEqual([], store.read_preferences("muster-gmbh"))
        kept = store.read_preferences("muster-gmbh", active_only=False)
        self.assertEqual(1, len(kept))
        self.assertFalse(kept[0]["active"])
        self.assertNotEqual("", kept[0]["deactivated_at"])

    def test_deactivating_twice_reports_no_change(self):
        pref_id = store.insert_preference("muster-gmbh", "Kurz.", "", "k", 1)
        store.deactivate_preference("muster-gmbh", pref_id)
        self.assertFalse(store.deactivate_preference("muster-gmbh", pref_id))

    def test_one_mandant_cannot_deactivate_anothers_preference(self):
        pref_id = store.insert_preference("muster-gmbh", "Kurz.", "", "k", 1)
        self.assertFalse(store.deactivate_preference("andere-gmbh", pref_id))
        self.assertEqual(1, len(store.read_preferences("muster-gmbh")))


if __name__ == "__main__":
    unittest.main()
