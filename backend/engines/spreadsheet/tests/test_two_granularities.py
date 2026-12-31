"""A chunk is a region, not a citation.

Retrieval returns up to 1200 characters and the model picks a claim out of it.
Nothing tells it WHICH sentence carried the claim, so a right chunk still
yields a drifty quote — the article's "the chunk is right, the pipeline
stopped there".

So the passage now arrives at two granularities: the one or two lines that
actually match the question, named as the place to quote, and the surrounding
chunk kept underneath as context. Same retrieval, no extra call.
"""
import unittest
from unittest import mock

from app.harness import passages
from app.harness.facts import FactStore
from app.harness.tools import ToolContext

CHUNK = (
    "Allgemeine Hinweise zur Buchfuehrung des laufenden Jahres.\n"
    "Die Umsatzsteuervoranmeldung ist bis zum 10. des Folgemonats einzureichen.\n"
    "Bei Dauerfristverlaengerung verschiebt sich die Frist um einen Monat.\n"
    "Weitere Regelungen bleiben unberuehrt."
)


class TestBestLines(unittest.TestCase):
    def test_the_matching_line_is_selected_not_the_first_one(self):
        lines = passages.best_lines(CHUNK, "Wann ist die Umsatzsteuervoranmeldung faellig?")
        self.assertIn("10. des Folgemonats", lines[0])

    def test_a_second_line_is_offered_when_it_also_matches(self):
        lines = passages.best_lines(
            CHUNK, "Umsatzsteuervoranmeldung Dauerfristverlaengerung", max_lines=2
        )
        self.assertEqual(2, len(lines))
        self.assertTrue(any("Dauerfrist" in line for line in lines))

    def test_a_line_that_matches_nothing_is_not_offered(self):
        lines = passages.best_lines(CHUNK, "Kryptowaehrung")
        self.assertEqual([], lines)

    def test_stopwords_alone_select_nothing(self):
        self.assertEqual([], passages.best_lines(CHUNK, "der die das und"))

    def test_a_german_ordinal_does_not_end_a_sentence(self):
        """Found while building this: a naive splitter cut 'bis zum 10.' off
        'des Folgemonats', turning the one line worth quoting into a fragment
        that answers nothing. Ordinals and abbreviations are everywhere in tax
        documents."""
        lines = passages.best_lines(
            "Die Voranmeldung ist bis zum 10. des Folgemonats einzureichen.",
            "Wann ist die Voranmeldung faellig?",
        )
        self.assertIn("10. des Folgemonats", lines[0])

    def test_a_year_ending_a_sentence_does_end_it(self):
        """The counterpart to the ordinal case: '2025. Die …' IS a boundary.
        A digit-lookbehind rule got this wrong and swallowed the next sentence
        into the quote; requiring a capital afterwards gets both right."""
        lines = passages.best_lines(
            "Umsatzsteuerbescheid 2025. Die Vorsteuer ist abziehbar.",
            "Ist die Vorsteuer abziehbar?",
        )
        self.assertIn("Vorsteuer ist abziehbar", lines[0])
        self.assertNotIn("Umsatzsteuerbescheid 2025", lines[0])

    def test_a_statute_abbreviation_is_not_split(self):
        lines = passages.best_lines(
            "Die Vorsteuer ist nach § 15 Abs. 1 UStG abziehbar.",
            "Vorsteuer abziehbar UStG",
        )
        self.assertIn("Abs. 1 UStG", lines[0])

    def test_a_date_is_not_cut_in_half_by_its_own_month(self):
        """Found 2026-07-31 while building 5.4, and the capital rule above got
        it wrong: a German month name IS capitalised, so 'bis zum 10. März'
        split after the ordinal and the quote ended '...bis zum 10.'. A
        deadline is the one thing in this corpus that must not be halved."""
        lines = passages.best_lines(
            "Die Abgabe muss bis zum 10. März erfolgen.",
            "Wann muss die Abgabe erfolgen?",
        )
        self.assertIn("10. März", lines[0])

    def test_a_sentence_really_ending_in_an_ordinal_still_splits(self):
        """The month exception must not become a blanket digit exception."""
        self.assertEqual(
            ["Die Frist endet am 10.", "Danach ist es zu spät."],
            passages.split_sentences("Die Frist endet am 10. Danach ist es zu spät."),
        )

    def test_empty_input_is_safe(self):
        self.assertEqual([], passages.best_lines("", "Umsatzsteuer"))
        self.assertEqual([], passages.best_lines(CHUNK, ""))


class TestSearchOutput(unittest.TestCase):
    def _run(self, hit_text, query="Wann ist die Umsatzsteuervoranmeldung faellig?"):
        from app.harness import tools

        service = mock.Mock()
        service.search.return_value = [
            {"filename": "hinweise.pdf", "text": hit_text, "page_number": 3}
        ]
        service.lookup_literal.return_value = []
        with mock.patch.object(tools, "get_knowledge_service", return_value=service):
            return tools.documents_search(
                {"query": query}, ToolContext(project_id="muster-gmbh", store=FactStore())
            )

    def test_the_precise_line_is_named_as_the_place_to_quote(self):
        result = self._run(CHUNK)
        self.assertIn("Belegstelle", result.text_de)
        self.assertIn("10. des Folgemonats", result.text_de)

    def test_the_full_chunk_is_still_supplied_as_context(self):
        result = self._run(CHUNK)
        self.assertIn("Allgemeine Hinweise zur Buchfuehrung", result.text_de)
        self.assertIn("Zusammenhang", result.text_de)

    def test_a_chunk_with_no_matching_line_still_reads_normally(self):
        result = self._run("Ein Absatz ganz ohne passende Begriffe.")
        self.assertNotIn("Belegstelle", result.text_de)
        self.assertIn("Ein Absatz ganz ohne", result.text_de)


if __name__ == "__main__":
    unittest.main()
