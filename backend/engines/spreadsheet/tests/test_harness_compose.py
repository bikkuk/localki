"""Phase 5 harness: the numbers rule.

Contract (spec 6): the model writes ⟦F1⟧, never digits. The lint runs on the
model's RAW text, where every legitimate figure is still a placeholder — so
any money-position digit there is unambiguously a defect. Money position =
adjacent to €/EUR, or carrying a thousands separator, or a decimal comma.
Years and small counts are NOT money positions and must pass.
"""

from __future__ import annotations

import unittest

from app.harness.compose import REDACTED_TOKEN, compose, find_money_defects
from app.harness.facts import FactSource, FactStore


def _store() -> FactStore:
    store = FactStore()
    store.register(
        44840.0,
        "VERIFIZIERT",
        FactSource(tool="spreadsheet.query", file="Bilanz_2024.xlsx",
                   sheet="Verbindlichkeiten", calc="SUMME über 20 Zeilen",
                   cells=("E2", "E21")),
    )
    return store


class MoneyLintTest(unittest.TestCase):
    def test_flags_money_positions(self):
        self.assertEqual(find_money_defects("Die Summe ist 44.840,00 €."), ["44.840,00 €"])
        self.assertEqual(find_money_defects("etwa 1234,50 gestiegen"), ["1234,50"])
        self.assertEqual(find_money_defects("rund 44.840 insgesamt"), ["44.840"])
        self.assertEqual(find_money_defects("ca. 900 EUR"), ["900 EUR"])

    def test_passes_years_counts_and_placeholders(self):
        self.assertEqual(find_money_defects("2024 gegenüber 2023"), [])
        self.assertEqual(find_money_defects("14 Positionen verglichen"), [])
        self.assertEqual(find_money_defects("Die Summe ist ⟦F1⟧."), [])
        self.assertEqual(find_money_defects("Blatt 3 von 7"), [])


class ComposeTest(unittest.TestCase):
    def test_substitutes_placeholder_into_segments(self):
        result = compose("Die Verbindlichkeiten sind auf ⟦F1⟧ gestiegen.", _store())
        self.assertTrue(result.clean)
        self.assertEqual(result.fact_ids, ["F1"])
        self.assertEqual(
            [(s["type"], s.get("text") or s.get("fact_id")) for s in result.segments],
            [("text", "Die Verbindlichkeiten sind auf "), ("fact", "F1"), ("text", " gestiegen.")],
        )
        self.assertEqual(result.segments[1]["display"], "44.840,00 €")
        self.assertEqual(result.segments[1]["badge"], "VERIFIZIERT")

    def test_bare_money_digit_is_redacted_and_reported(self):
        result = compose("Die Summe ist 44.840,00 €.", _store())
        self.assertFalse(result.clean)
        self.assertEqual(result.defects, ["44.840,00 €"])
        rendered = "".join(s.get("text", "") for s in result.segments)
        self.assertIn(REDACTED_TOKEN, rendered)
        self.assertNotIn("44.840,00", rendered)

    def test_unknown_placeholder_never_renders_raw(self):
        result = compose("Der Wert ⟦F9⟧ ist hoch.", _store())
        self.assertFalse(result.clean)
        rendered = "".join(s.get("text", "") for s in result.segments)
        self.assertNotIn("⟦", rendered)
        self.assertNotIn("F9", rendered)
        self.assertIn(REDACTED_TOKEN, rendered)
        self.assertTrue(any("F9" in d for d in result.defects))

    def test_multiple_placeholders_and_repeat_reference(self):
        store = _store()
        store.register(38215.0, "VERIFIZIERT", FactSource(tool="spreadsheet.query"))
        result = compose("⟦F1⟧ gegenüber ⟦F2⟧, also wieder ⟦F1⟧.", store)
        self.assertTrue(result.clean)
        self.assertEqual(result.fact_ids, ["F1", "F2"])
        self.assertEqual(sum(1 for s in result.segments if s["type"] == "fact"), 3)


if __name__ == "__main__":
    unittest.main()
