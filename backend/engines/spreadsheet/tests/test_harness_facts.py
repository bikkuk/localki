"""Phase 5 harness: fact store, German money formatting, derived figures.

Contract (docs/superpowers/specs/agentic-harness.md 6):
  - Every figure the harness shows is a registered Fact with a badge and a
    provenance record. The model never writes digits.
  - Derived figures are computed server-side from already-registered facts;
    a derived fact carries the WEAKEST badge of its inputs, so an UNGEPRUEFT
    input can never yield a VERIFIZIERT result.
"""

from __future__ import annotations

import unittest

from app.harness.facts import (
    FactSource,
    FactStore,
    UnknownFactError,
    format_money_de,
)


class FormatMoneyTest(unittest.TestCase):
    def test_german_thousands_and_decimal_separators(self):
        self.assertEqual(format_money_de(44840.0), "44.840,00 €")
        self.assertEqual(format_money_de(6625.5), "6.625,50 €")
        self.assertEqual(format_money_de(-1234567.89), "-1.234.567,89 €")
        self.assertEqual(format_money_de(0.0), "0,00 €")


class FactStoreTest(unittest.TestCase):
    def setUp(self):
        self.store = FactStore()
        self.source = FactSource(
            tool="spreadsheet.query",
            file="Bilanz_2024.xlsx",
            sheet="Verbindlichkeiten",
            calc="SUMME über 20 Zeilen",
            cells=("E2", "E3", "E21"),
        )

    def test_ids_are_sequential_and_values_round_trip(self):
        first = self.store.register(44840.0, "VERIFIZIERT", self.source)
        second = self.store.register(38215.0, "VERIFIZIERT", self.source)
        self.assertEqual(first.id, "F1")
        self.assertEqual(second.id, "F2")
        self.assertEqual(first.display, "44.840,00 €")
        self.assertIs(self.store.get("F1"), first)
        self.assertIsNone(self.store.get("F9"))
        self.assertEqual([f.id for f in self.store.all()], ["F1", "F2"])

    def test_as_dict_carries_full_provenance(self):
        fact = self.store.register(44840.0, "VERIFIZIERT", self.source)
        payload = fact.as_dict()
        self.assertEqual(payload["id"], "F1")
        self.assertEqual(payload["display"], "44.840,00 €")
        self.assertEqual(payload["badge"], "VERIFIZIERT")
        self.assertEqual(payload["source"]["file"], "Bilanz_2024.xlsx")
        self.assertEqual(payload["source"]["cells"], ["E2", "E3", "E21"])


class DeriveTest(unittest.TestCase):
    def setUp(self):
        self.store = FactStore()
        src = FactSource(tool="spreadsheet.query", file="Bilanz_2024.xlsx", sheet="V")
        self.a = self.store.register(44840.0, "VERIFIZIERT", src)
        self.b = self.store.register(38215.0, "VERIFIZIERT", src)

    def test_diff_computes_and_records_calc(self):
        result = self.store.derive("diff", ["F1", "F2"])
        self.assertEqual(result.id, "F3")
        self.assertAlmostEqual(result.value, 6625.0)
        self.assertEqual(result.display, "6.625,00 €")
        self.assertEqual(result.badge, "VERIFIZIERT")
        self.assertEqual(result.source.tool, "facts.derive")
        self.assertEqual(result.source.file, "berechnet")
        self.assertEqual(result.source.calc, "44.840,00 € − 38.215,00 €")

    def test_sum_and_pct_change(self):
        total = self.store.derive("sum", ["F1", "F2"])
        self.assertAlmostEqual(total.value, 83055.0)
        pct = self.store.derive("pct_change", ["F2", "F1"])
        self.assertAlmostEqual(pct.value, 17.3361, places=3)
        self.assertTrue(pct.display.endswith("%"))

    def test_weakest_badge_wins(self):
        src = FactSource(tool="spreadsheet.query", file="x.xlsx")
        self.store.register(10.0, "UNGEPRUEFT", src)  # F3
        result = self.store.derive("diff", ["F1", "F3"])
        self.assertEqual(result.badge, "UNGEPRUEFT")

    def test_unknown_fact_and_bad_arity_refuse(self):
        with self.assertRaises(UnknownFactError):
            self.store.derive("diff", ["F1", "F99"])
        with self.assertRaises(ValueError):
            self.store.derive("diff", ["F1"])
        with self.assertRaises(ValueError):
            self.store.derive("multiply", ["F1", "F2"])
        with self.assertRaises(ZeroDivisionError):
            zero = self.store.register(0.0, "VERIFIZIERT", FactSource(tool="t"))
            self.store.derive("pct_change", [zero.id, "F1"])


if __name__ == "__main__":
    unittest.main()
