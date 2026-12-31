"""BUG-F03/F04: the German question has to reach the English label.

The user's document is German; its numbers sit under SAP column headers written in
English. The two tests that matter are not "does the dict load" but:
  - a German question carries the English spelling into the query, and back;
  - the BM25 half of the fusion — the half that matches a literal header —
    actually ranks that header's chunk first once it does.

Everything here runs offline: no Ollama, no Chroma.
"""

from __future__ import annotations

import unittest

from core.ai_core.memory.service import KnowledgeService
from core.query_rewriter import _MAX_APPENDED_TERMS, expand_query, expansion_terms


class ExpansionTest(unittest.TestCase):
    def test_german_question_carries_the_english_label(self):
        """The user's exact question. 'prepayments' is what the document says."""
        expanded = expand_query("Gibt es Vorauszahlungen?")
        self.assertIn("prepayments", expanded)
        self.assertIn("advance payments", expanded)
        self.assertIn("Gibt es Vorauszahlungen?", expanded)  # never replaced

    def test_english_question_carries_the_german_label(self):
        """BUG-F04: she also asked in English about a German balance sheet."""
        self.assertIn("Grundstück", expand_query("does the company own real estate?"))

    def test_matches_through_german_inflection(self):
        """The balance sheet line reads 'Grundstücke', the map says 'Grundstück'."""
        self.assertIn("real estate", expand_query("Wie hoch sind die Grundstücke?"))
        self.assertIn("provision", expand_query("Rückstellungen 2023"))

    def test_matches_the_umlaut_free_spelling(self):
        """Half the corpus is transliterated; 'Rueckstellung' is the same word."""
        self.assertIn("provision", expand_query("Rueckstellungen im Abschluss"))

    def test_expands_the_abbreviation_the_user_uses(self):
        expanded = expand_query("Wie hoch ist die KSt-Rückstellung?")
        self.assertIn("Körperschaftsteuer", expanded)
        self.assertIn("provision", expanded)

    def test_a_term_in_two_groups_keeps_both(self):
        """'liabilities' is Verbindlichkeiten AND Fremdkapital — merged, not overwritten."""
        terms = expansion_terms("what are the liabilities?")
        self.assertIn("Verbindlichkeiten", terms)
        self.assertIn("Fremdkapital", terms)

    def test_unknown_question_is_returned_untouched(self):
        question = "Wann ist der Termin mit dem Finanzamt?"
        self.assertEqual(question, expand_query(question))
        self.assertEqual([], expansion_terms(question))

    def test_expansion_is_capped_and_deduplicated(self):
        terms = expansion_terms(
            "Vorauszahlungen Rückstellung Forderungen Verbindlichkeiten "
            "Anlagevermögen Umlaufvermögen Eigenkapital Grundstück"
        )
        self.assertLessEqual(len(terms), _MAX_APPENDED_TERMS)
        self.assertEqual(len(terms), len(set(terms)))


class Bm25TokenTest(unittest.TestCase):
    def test_punctuation_does_not_hide_a_column_header(self):
        """'Prepayments:' used to index as a token no query could produce."""
        self.assertEqual(
            KnowledgeService._bm25_tokens("prepayments"),
            KnowledgeService._bm25_tokens("Prepayments:"),
        )
    def test_the_spellings_of_one_word_become_one_token(self):
        """The corpus writes 'Grundstuecke', the map says 'Grundstück', the user
        types 'Grundstücke'. BM25 matches literally, so all three must fold
        onto the same token or the lexical half never fires.
        """
        one = KnowledgeService._bm25_tokens("Grundstueck")
        self.assertEqual(one, KnowledgeService._bm25_tokens("Grundstücke"))
        self.assertEqual(one, KnowledgeService._bm25_tokens("|Grundstuecke|"))
        self.assertEqual(
            KnowledgeService._bm25_tokens("Rueckstellungen"),
            KnowledgeService._bm25_tokens("Rückstellung"),
        )

    def test_german_query_now_ranks_the_english_labelled_chunk_first(self):
        """The end-to-end claim, minus the embedder: BM25 alone finds it."""
        from rank_bm25 import BM25Okapi

        chunks = [
            "Umsatzerloese und sonstige betriebliche Ertraege des Geschaeftsjahres.",
            "SAP-Auszug | Prepayments: three quarterly payments to the tax office.",
            "Anlagevermoegen: Betriebs- und Geschaeftsausstattung, Fuhrpark.",
        ]
        index = BM25Okapi([KnowledgeService._bm25_tokens(c) for c in chunks])

        question = "Gibt es Vorauszahlungen?"
        before = index.get_scores(KnowledgeService._bm25_tokens(question))
        after = index.get_scores(KnowledgeService._bm25_tokens(expand_query(question)))

        self.assertEqual(0.0, max(before), "raw question must miss — that is the bug")
        self.assertEqual(1, int(after.argmax()))
        self.assertGreater(after[1], 0.0)


if __name__ == "__main__":
    unittest.main()
