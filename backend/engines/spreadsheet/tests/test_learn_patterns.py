"""Counts, competitors, thresholds — and the guard against a split key space."""
import unittest
from unittest import mock

from app.learn import patterns
from app.learn.observations import SourceKind, record
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class _PatternCase(_StoreCase):
    def book(self, value="6805", times=1, vendor="Telekom Deutschland GmbH",
             project_id="muster-gmbh", source=SourceKind.HISTORIE, day=1):
        for i in range(times):
            record(project_id, "buchung.konto", vendor, value, source,
                   f"RE-{value}-{i}", observed_at=f"2026-03-{day + i:02d}T09:00:00+00:00")


class TestOutcomes(_PatternCase):
    def test_an_unknown_vendor_refuses_and_shows_the_key_it_looked_up(self):
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Unbekannt GmbH")
        self.assertEqual(patterns.KEIN_TREFFER, result.outcome)
        self.assertFalse(result.is_proposal)
        self.assertIn("unbekannt", result.text_de)

    def test_below_the_threshold_there_is_no_value_only_a_count(self):
        self.book(times=2)
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.ZU_WENIG, result.outcome)
        self.assertFalse(result.is_proposal)
        self.assertIn("erst 2", result.text_de)
        self.assertNotIn("Vorschlag zu", result.text_de)

    def test_at_the_threshold_it_proposes_with_its_count_and_its_provenance(self):
        self.book(times=3)
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.EINDEUTIG, result.outcome)
        self.assertTrue(result.is_proposal)
        self.assertEqual("6805", result.pattern.value)
        self.assertEqual(3, result.pattern.n)
        self.assertIn("3-mal", result.text_de)
        self.assertIn("03.03.2026", result.text_de)
        self.assertIn("eigenen Buchungen", result.text_de)
        self.assertIn("keine gepruefte", result.text_de)

    def test_a_competing_value_names_both_and_refuses_to_choose(self):
        self.book(value="6805", times=5, day=1)
        self.book(value="6815", times=2, day=10)
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.UNEINDEUTIG, result.outcome)
        self.assertIn("„6805“ 5-mal", result.text_de)
        self.assertIn("„6815“ 2-mal", result.text_de)
        self.assertIn("entscheiden", result.text_de)
        self.assertEqual((("6815", 2),), result.competing)

    def test_a_minority_value_is_never_silently_dropped(self):
        # The majority alone would read as certainty. It is not.
        self.book(value="6805", times=3)
        self.book(value="6815", times=1, day=20)
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.UNEINDEUTIG, result.outcome)
        self.assertIn("6815", result.text_de)


class TestIdentity(_PatternCase):
    def test_three_spellings_count_as_one_vendor(self):
        for raw in ("Telekom Deutschland GmbH", "TELEKOM DEUTSCHLAND GMBH",
                    "Telekom Deutschland G.m.b.H."):
            self.book(vendor=raw, times=1)
        result = patterns.lookup("muster-gmbh", "buchung.konto",
                                 "telekom deutschland g.m.b.h.")
        self.assertEqual(patterns.EINDEUTIG, result.outcome)
        self.assertEqual(3, result.pattern.n)

    def test_a_competitor_is_a_different_key_and_gets_nothing(self):
        self.book(vendor="Telekom Deutschland GmbH", times=5)
        result = patterns.lookup("muster-gmbh", "buchung.konto",
                                 "Telefónica Germany GmbH & Co. OHG")
        self.assertEqual(patterns.KEIN_TREFFER, result.outcome)

    def test_one_mandant_never_sees_anothers_counts(self):
        self.book(project_id="muster-gmbh", times=5)
        result = patterns.lookup("andere-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.KEIN_TREFFER, result.outcome)

    def test_an_unknown_scope_refuses_rather_than_searching(self):
        result = patterns.lookup("muster-gmbh", "buchung.erfunden", "Telekom GmbH")
        self.assertEqual(patterns.KEIN_TREFFER, result.outcome)
        self.assertIn("Lernbereich", result.text_de)


class TestTheNormVersionGuard(_PatternCase):
    def test_a_stale_key_version_refuses_instead_of_counting_a_split_space(self):
        from app.learn import store

        self.book(times=5)
        store.insert_observation("muster-gmbh", "buchung.konto",
                                 "Telekom Deutschland GmbH", "telekom deutschland gmbh",
                                 0, "6805", "HISTORIE", "alt")
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.VERSION_KONFLIKT, result.outcome)
        self.assertFalse(result.is_proposal)
        self.assertIn("Normalisierung", result.text_de)
        self.assertIn("recompute_learned_keys", result.text_de)


    def test_the_script_the_refusal_names_actually_resolves_it(self):
        import importlib.util
        from pathlib import Path

        from app.learn import store

        self.book(times=5)
        store.insert_observation("muster-gmbh", "buchung.konto",
                                 "Telekom Deutschland GmbH", "telekom deutschland gmbh",
                                 0, "6805", "HISTORIE", "alt")
        script = (Path(__file__).resolve().parents[3] / "scripts"
                  / "recompute_learned_keys.py")
        spec = importlib.util.spec_from_file_location("recompute_learned_keys", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with mock.patch.object(module, "db_path", return_value=self.db):
            module.recompute(apply=False)   # preview writes nothing
            self.assertEqual(patterns.VERSION_KONFLIKT,
                             patterns.lookup("muster-gmbh", "buchung.konto",
                                             "Telekom Deutschland GmbH").outcome)
            module.recompute(apply=True)

        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.EINDEUTIG, result.outcome)
        # The recomputed row folds onto the same key, so the count grows to six.
        self.assertEqual(6, result.pattern.n)


class TestThresholdIsConfigurable(_PatternCase):
    def test_raising_the_minimum_withholds_a_proposal_that_used_to_pass(self):
        self.book(times=3)
        from app.core.config import settings

        with mock.patch.object(settings, "learn_min_observations", 10):
            result = patterns.lookup("muster-gmbh", "buchung.konto",
                                     "Telekom Deutschland GmbH")
        self.assertEqual(patterns.ZU_WENIG, result.outcome)
        self.assertIn("noetig: 10", result.text_de)


if __name__ == "__main__":
    unittest.main()
