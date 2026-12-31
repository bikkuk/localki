"""The absence proof for the numeric path (BLOCKER, dry run 2026-08-04).

VERIFIZIERT used to mean "the generated SQL returned rows". It did not mean
"this workbook is about what you asked". The three questions below are the ones
that actually came back badged VERIFIZIERT from the real engine, with the model
bypassed entirely; the legitimate ones are the ones that must keep working.

The asymmetry that decides every trade-off here: a false refusal costs the user a
rephrase, and a false VERIFIZIERT costs her the trust the whole product is
built on. When in doubt this guard stays quiet — it speaks only on positive
evidence that the subject is absent.
"""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.core.answerability import check, content_terms, refusal_de

_LABELS = [
    # (sheet_name, label_text, canonical_label, header_text, section_title)
    ("Belege_OCR", "Bruttobetrag", "brutto", "Betrag brutto", "Belege"),
    ("Belege_OCR", "Lieferant", "lieferant", "Name", "Belege"),
    ("ESt_2024_messy", "Umsatzerloese", "umsatz", "Umsatz 2024", "Gewinnermittlung"),
    ("ESt_2024_messy", "Grundstuecke", "grundstueck", "Anlagevermoegen", "Bilanz"),
    ("Kontenabgleich", "Vorauszahlungen", "vorauszahlung", "prepayments", "SAP"),
]


def _workbook_db(tmp: Path) -> str:
    db_path = tmp / "engine.sqlite3"
    with sqlite3.connect(db_path) as connection:
        connection.execute("""
            CREATE TABLE workbook_canonical_facts (
                file_path TEXT, file_name TEXT, sheet_name TEXT,
                label_text TEXT, canonical_label TEXT, label_normalized TEXT,
                header_text TEXT, section_title TEXT, period_text TEXT,
                year_hint TEXT, total_kind TEXT, value_text TEXT
            )
        """)
        for sheet, label, canonical, header, section in _LABELS:
            connection.execute(
                "INSERT INTO workbook_canonical_facts VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("C:/w/mappe.xlsx", "mappe.xlsx", sheet, label, canonical,
                 canonical, header, section, "2024", "2024", "", "Bitcoin"),
            )
    return str(db_path)


class _Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = _workbook_db(Path(self.tmp.name))

    def absent(self, question: str, **kw):
        return check(self.db, "mappe.xlsx", question, **kw).provable_absence


class TheQuestionsThatFailedTest(_Case):
    """Verbatim from the dry run. Every one came back VERIFIZIERT."""

    def test_krypto_umsatz_is_provably_absent(self):
        self.assertTrue(self.absent(
            "Wie hoch war der Umsatz mit Kryptowaehrungen im Jahr 2019?"))

    def test_mitarbeiter_in_neuseeland_is_provably_absent(self):
        self.assertTrue(self.absent(
            "Wie viele Mitarbeiter hat die Gesellschaft in Neuseeland?"))

    def test_bitcoin_bestand_is_provably_absent(self):
        self.assertTrue(self.absent("Wie hoch ist der Bitcoin-Bestand?"))

    def test_a_value_in_a_cell_is_not_what_the_sheet_is_about(self):
        # "Bitcoin" sits in value_text in the fixture. A question word that
        # matches a stored VALUE must not count as grounding, or any workbook
        # containing the string anywhere would certify any question about it.
        result = check(self.db, "mappe.xlsx", "Wie hoch ist der Bitcoin-Bestand?")
        self.assertIn("bitcoin", result.missing)


class LegitimateQuestionsMustSurviveTest(_Case):
    """False refusals are the cost of this guard. Keep them at zero here."""

    def test_the_question_that_works_today_still_works(self):
        self.assertFalse(self.absent(
            "Wie hoch ist die Summe der Bruttobetraege im Blatt Belege_OCR?"))

    def test_a_german_compound_grounds_on_its_stem(self):
        # Label "Brutto", question "Bruttobetraege": the label sits inside the
        # question word, which the reverse direction has to catch.
        self.assertFalse(self.absent("Wie hoch sind die Bruttobetraege?"))

    def test_a_stem_grounds_on_the_longer_label(self):
        # Question "Umsatz", label "Umsatzerloese": the ordinary direction.
        self.assertFalse(self.absent("Wie hoch ist der Umsatz?"))

    def test_an_umlaut_spelling_still_grounds(self):
        self.assertFalse(self.absent("Besitzt die Gesellschaft Grundstücke?"))

    def test_aggregation_words_never_have_to_be_labels(self):
        self.assertEqual([], content_terms("Wie hoch ist die Summe im Blatt?"))

    def test_a_question_without_content_words_is_not_provable(self):
        self.assertFalse(self.absent("Wie hoch ist das?"))

    def test_an_english_sap_label_grounds_a_german_question(self):
        # BUG-F03 lives here: the workbook labels the column "prepayments".
        # Without the synonym expansion this guard would refuse exactly the
        # question F03 was built to make work.
        self.assertFalse(self.absent(
            "Gibt es Vorauszahlungen?",
            synonym_fn=lambda term: ["prepayments"] if "voraus" in term else []))

    def test_a_synonym_of_one_word_may_not_vouch_for_another(self):
        # The bug this API shape exists to prevent. Passing the whole expanded
        # query as a shared pool made the check vacuous: "Umsatz" has a known
        # translation, and that grounded "Kryptowaehrungen" too, so nothing was
        # ever reported missing and the guard silently did nothing.
        self.assertTrue(self.absent(
            "Wie hoch war der Umsatz mit Kryptowaehrungen im Jahr 2019?",
            # As the real map behaves: "Umsatz" has translations, the coin does
            # not. Umsatz being grounded must not carry Kryptowaehrungen with it.
            synonym_fn=lambda term: ["revenue"] if term == "umsatz" else []))


class EnglishQuestionsTest(_Case):
    """The guard was silently off for English: German capitalisation yielded
    no subjects, so every English question passed through untouched. The
    client has non-German companies; these are the same questions in English."""

    def test_the_english_equivalents_are_refused(self):
        for question in (
            "What are the Bitcoin holdings?",
            "Bitcoin holdings?",
            "How many employees does the company have in New Zealand?",
            "headcount in New Zealand?",
            "What was the revenue from cryptocurrencies in 2019?",
        ):
            with self.subTest(question=question):
                self.assertTrue(self.absent(question))

    def test_a_synonym_still_may_not_vouch_for_another_word(self):
        result = check(self.db, "mappe.xlsx",
                       "What was the revenue from cryptocurrencies in 2019?",
                       synonym_fn=lambda term: ["Umsatzerloese"] if term == "revenue" else [])
        self.assertEqual(result.missing, ("cryptocurrencies",))

    def test_a_legitimate_english_question_about_a_present_label_survives(self):
        self.assertFalse(self.absent(
            "What is the total of the gross amounts in sheet Belege_OCR?"))

    def test_an_english_question_grounds_through_the_synonym_map(self):
        self.assertFalse(self.absent(
            "What were the advance payments?",
            synonym_fn=lambda term: ["Vorauszahlungen"] if term == "advance" else []))

    def test_question_verbs_and_qualifiers_are_not_subjects(self):
        self.assertEqual(content_terms("How much did we pay in total last year?"), [])
        self.assertEqual(content_terms("What were the reported annual amounts?"), [])

    def test_the_german_rule_is_untouched_for_german_questions(self):
        self.assertEqual(content_terms("Besitzt die Gesellschaft Grundstücke?"),
                         ["grundstuecke"])
        self.assertEqual(
            content_terms("Wie hoch war der Umsatz mit Kryptowaehrungen im Jahr 2019?"),
            ["umsatz", "kryptowaehrungen"])


class MixedQuestionsTest(_Case):
    """German grammar, an English (SAP) word in lower case."""

    def test_a_known_english_term_in_a_german_question_is_a_subject(self):
        known = {"prepayments", "dividends"}.__contains__
        self.assertEqual(content_terms("Wie hoch sind die prepayments?", known),
                         ["prepayments"])
        self.assertFalse(self.absent("Wie hoch sind die prepayments?", known_term_fn=known))
        self.assertTrue(self.absent("Wie hoch sind die dividends?", known_term_fn=known))

    def test_unknown_lowercase_words_stay_out_of_a_german_question(self):
        """Verbs and adjectives: "gezahlten" must never have to be a label."""
        self.assertEqual(
            content_terms("Wie hoch waren die gezahlten Vorauszahlungen?",
                          {"prepayments"}.__contains__),
            ["vorauszahlungen"])

    def test_the_route_recognises_map_terms_only(self):
        from app.api.routes.spreadsheet import _is_domain_term
        self.assertTrue(_is_domain_term("prepayments"))
        self.assertFalse(_is_domain_term("gezahlten"))


class ShortStringsAreNotEvidenceTest(unittest.TestCase):
    """Substring grounding, tightened where it stopped being evidence."""

    def _db(self, *labels):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "engine.sqlite3"
        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "CREATE TABLE workbook_canonical_facts (file_path TEXT, file_name TEXT, "
                "sheet_name TEXT, label_text TEXT, canonical_label TEXT, "
                "label_normalized TEXT, header_text TEXT, section_title TEXT, "
                "period_text TEXT, year_hint TEXT, total_kind TEXT, value_text TEXT)")
            for sheet, label in labels:
                connection.execute(
                    "INSERT INTO workbook_canonical_facts VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("C:/w/m.xlsx", "m.xlsx", sheet, label, "", "", "", "", "", "", "", ""))
        return str(db_path)

    def test_a_function_word_in_a_label_grounds_nothing(self):
        db = self._db(("Belege", "Summe der Bruttobetraege"))
        result = check(db, "m.xlsx", "Wie viele Kinder hat der Mandant?")
        self.assertEqual(result.missing, ("kinder",))

    def test_a_sheet_name_fragment_grounds_nothing(self):
        """'ESt' (from ESt_2024) used to ground 'Bestand' and 'interest'."""
        db = self._db(("ESt_2024_messy", "Umsatzerloese"))
        self.assertTrue(check(db, "m.xlsx", "Wie hoch ist der Bestand?").provable_absence)
        self.assertTrue(check(db, "m.xlsx", "What is the interest expense?").provable_absence)

    def test_a_short_term_grounds_only_on_a_whole_word(self):
        db = self._db(("Lohn", "Gehaelter August"))
        self.assertTrue(check(db, "m.xlsx", "Wie hoch ist die USt?").provable_absence)
        db = self._db(("Steuern", "USt Zahllast"))
        self.assertFalse(check(db, "m.xlsx", "Wie hoch ist die USt?").provable_absence)

    def test_compounds_still_ground_both_ways(self):
        db = self._db(("Belege", "Brutto"), ("Bescheide", "Umsatzsteuerbescheid"))
        self.assertFalse(check(db, "m.xlsx", "Wie hoch sind die Bruttobetraege?").provable_absence)
        self.assertFalse(check(db, "m.xlsx", "Wie hoch ist die Umsatzsteuer?").provable_absence)

    def test_a_terse_question_checks_its_first_word_too(self):
        """'Bitcoin-Bestand?' against a workbook that has a Kassenbestand:
        Bestand grounds, Bitcoin must not ride along unchecked."""
        db = self._db(("Kasse", "Kassenbestand"))
        self.assertEqual(check(db, "m.xlsx", "Bitcoin-Bestand?").missing, ("bitcoin",))


class NeverGuessTest(_Case):
    def test_an_empty_workbook_proves_nothing(self):
        empty = _workbook_db(Path(tempfile.mkdtemp()))
        with sqlite3.connect(empty) as connection:
            connection.execute("DELETE FROM workbook_canonical_facts")
        self.assertFalse(check(empty, "mappe.xlsx", "Bitcoin?").provable_absence)

    def test_an_unreadable_database_proves_nothing(self):
        self.assertFalse(
            check("Z:/gibt/es/nicht.sqlite3", "mappe.xlsx", "Bitcoin?").provable_absence)

    def test_an_unknown_workbook_proves_nothing(self):
        self.assertFalse(check(self.db, "andere.xlsx", "Bitcoin?").provable_absence)


class RefusalTextTest(_Case):
    def test_the_reason_names_the_missing_words_and_no_figure(self):
        result = check(self.db, "mappe.xlsx", "Wie hoch ist der Bitcoin-Bestand?")
        text = refusal_de(result, "mappe.xlsx")
        self.assertIn("bitcoin", text.lower())
        self.assertIn("mappe.xlsx", text)
        self.assertFalse(any(character.isdigit() for character in text.replace("mappe.xlsx", "")))


if __name__ == "__main__":
    unittest.main()
