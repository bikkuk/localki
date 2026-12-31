"""Identity is her setup, not our inference — and absent means refuse (5.7a D1)."""
import unittest

from app.datev import profile
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class _ProfileCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self._patch_path(profile, "db_path")

    def complete(self, project_id="muster-gmbh", **over):
        fields = dict(beraternummer="1001", mandantennummer="456",
                      wirtschaftsjahr_beginn="20260101", sachkontenlaenge=4,
                      kontenrahmen="SKR03", waehrung="EUR")
        fields.update(over)
        profile.save(project_id, **fields)


class TestProfile(_ProfileCase):
    def test_a_complete_profile_round_trips(self):
        self.complete()
        loaded = profile.load("muster-gmbh")
        self.assertEqual("1001", loaded.beraternummer)
        self.assertEqual(4, loaded.sachkontenlaenge)
        self.assertEqual("SKR03", loaded.kontenrahmen)

    def test_no_profile_at_all_refuses_in_german_naming_what_to_do(self):
        with self.assertRaises(profile.ProfileIncompleteError) as caught:
            profile.load("muster-gmbh")
        self.assertIn("DATEV-Einstellungen", str(caught.exception))

    def test_a_missing_beraternummer_refuses_naming_that_field(self):
        with self.assertRaises(profile.ProfileIncompleteError) as caught:
            self.complete(beraternummer="")
        self.assertIn("Beraternummer", str(caught.exception))

    def test_an_unknown_kontenrahmen_refuses_rather_than_defaulting_to_skr03(self):
        with self.assertRaises(profile.ProfileIncompleteError) as caught:
            self.complete(kontenrahmen="SKR99")
        self.assertIn("SKR03", str(caught.exception))

    def test_a_non_numeric_beraternummer_is_refused(self):
        with self.assertRaises(profile.ProfileIncompleteError):
            self.complete(beraternummer="10O1")

    def test_a_wirtschaftsjahr_in_the_wrong_shape_is_refused(self):
        with self.assertRaises(profile.ProfileIncompleteError) as caught:
            self.complete(wirtschaftsjahr_beginn="01.01.2026")
        self.assertIn("JJJJMMTT", str(caught.exception))

    def test_two_mandanten_never_share_a_profile(self):
        self.complete(project_id="muster-gmbh", beraternummer="1001")
        self.complete(project_id="schmidt-gmbh", beraternummer="2002")
        self.assertEqual("1001", profile.load("muster-gmbh").beraternummer)
        self.assertEqual("2002", profile.load("schmidt-gmbh").beraternummer)

    def test_saving_twice_updates_rather_than_duplicating(self):
        self.complete()
        self.complete(beraternummer="9999")
        self.assertEqual("9999", profile.load("muster-gmbh").beraternummer)

    def test_a_row_that_went_stale_in_the_db_still_refuses_on_load(self):
        """A profile written before a validation rule existed must not sneak through."""
        self.complete()
        import sqlite3
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE datev_profile SET kontenrahmen = 'SKR99'")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(profile.ProfileIncompleteError):
            profile.load("muster-gmbh")
