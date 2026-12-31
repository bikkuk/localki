"""The double money gate, and caps that refuse instead of truncating."""
import unittest
from unittest import mock

from app.learn import preferences, store
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class TestTheWriteGate(_StoreCase):
    def test_an_ordinary_rule_is_stored(self):
        pref_id = preferences.record_from_correction(
            "muster-gmbh", "Nenne bei Berichten immer die Mandantennummer.",
            "berichte", "korrektur-1", 2)
        self.assertIsNotNone(pref_id)
        self.assertEqual(1, len(store.read_preferences("muster-gmbh")))

    def test_a_rule_carrying_a_money_figure_is_refused(self):
        for bad in (
            "Der offene Betrag beträgt 12.480 €.",
            "Runde immer auf 1.234,56 EUR.",
            "Nimm 44.840 als Ausgangswert.",
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(
                    preferences.record_from_correction("muster-gmbh", bad, "", "k", 1))
        self.assertEqual([], store.read_preferences("muster-gmbh"))

    def test_a_year_or_a_count_is_not_a_money_figure(self):
        self.assertIsNotNone(preferences.record_from_correction(
            "muster-gmbh", "Berichte beziehen sich immer auf 2024.", "", "k", 1))

    def test_empty_and_overlong_rules_are_dropped(self):
        self.assertIsNone(preferences.record_from_correction("muster-gmbh", "", "", "k", 1))
        self.assertIsNone(preferences.record_from_correction("muster-gmbh", "kurz", "", "k", 1))
        self.assertIsNone(preferences.record_from_correction(
            "muster-gmbh", "x" * 5000, "", "k", 1))

    def test_it_never_raises_even_when_the_store_is_unusable(self):
        with mock.patch.object(store, "insert_preference", side_effect=OSError("weg")):
            self.assertIsNone(preferences.record_from_correction(
                "muster-gmbh", "Antworten kurz halten bitte.", "", "k", 1))


class TestTheInjectionGate(_StoreCase):
    def test_a_money_figure_written_straight_into_the_table_is_still_dropped(self):
        # This is the whole reason there are two gates: this row bypassed the
        # first one, and nothing else would ever look at it again.
        store.insert_preference("muster-gmbh", "Der offene Betrag beträgt 12.480 €.",
                                "", "direkt", 9)
        store.insert_preference("muster-gmbh", "Antworten kurz halten.", "", "ok", 1)
        block = preferences.for_prompt("muster-gmbh")
        self.assertNotIn("12.480", block)
        self.assertIn("Antworten kurz halten.", block)

    def test_the_block_is_empty_when_nothing_qualifies(self):
        self.assertEqual("", preferences.for_prompt("muster-gmbh"))
        self.assertEqual("", preferences.for_prompt(""))

    def test_higher_priority_comes_first(self):
        preferences.record_from_correction("muster-gmbh", "Regel mit Prioritaet eins.",
                                           "", "a", 1)
        preferences.record_from_correction("muster-gmbh", "Regel mit Prioritaet drei.",
                                           "", "b", 3)
        block = preferences.for_prompt("muster-gmbh")
        self.assertLess(block.index("drei"), block.index("eins"))


class TestTheCaps(_StoreCase):
    def _fill(self, count, text=None):
        for i in range(count):
            store.insert_preference(
                "muster-gmbh", text or f"Gespeicherte Lernregel Nummer {i} beachten.",
                "", f"k{i}", 1)

    def test_at_most_learn_max_preferences_entries_are_injected(self):
        self._fill(50)
        with mock.patch.object(preferences.settings, "learn_max_preference_chars", 100_000):
            lines = preferences.active_texts("muster-gmbh")
        self.assertEqual(preferences.settings.learn_max_preferences, len(lines))

    def test_the_character_cap_drops_a_whole_entry_never_half_a_sentence(self):
        self._fill(5, text="A" * 400 + " Regel.")
        texts = preferences.active_texts("muster-gmbh")
        joined = "".join(texts)
        self.assertLessEqual(len(joined), preferences.settings.learn_max_preference_chars)
        for text in texts:
            self.assertTrue(text.endswith("Regel."), "an entry was truncated mid-sentence")

    def test_a_pathological_store_still_yields_a_bounded_block(self):
        self._fill(200)
        block = preferences.for_prompt("muster-gmbh")
        self.assertLessEqual(
            len(block),
            preferences.settings.learn_max_preference_chars
            + preferences.settings.learn_max_preferences * 4 + 200,
        )


if __name__ == "__main__":
    unittest.main()
