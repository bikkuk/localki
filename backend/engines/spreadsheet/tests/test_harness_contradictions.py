"""BUG-F05: the same label, two different values, one silently chosen.

The user's document carries ``Vorauszahlungen`` twice — once as a placeholder zero
on one tab, and once in an SAP account listing as three quarterly payments. The
app retrieved the zero and stopped. Rule 9 of the harness prompt already tells
the model to name every occurrence; nothing on the SHIPPING path detected the
contradiction, so rule 9 fired on nothing. ``rag_agent._find_contradictions``
did it for the ``?dev=1`` shell, which the user never opens.

Three things this must get right that the dev-shell version does not:

- **Every occurrence**, not the first two. "Never silently pick one" is the
  whole requirement, and reporting two of three is still picking.
- **Values compare as numbers.** ``104.250`` and ``104.250,00`` are one figure;
  reporting them as a contradiction would train the user to ignore the warning.
- **The label is the whole line prefix.** A single trailing token turns
  ``Steuerrueckstellungen gesamt`` into ``gesamt``, which is exactly how
  BUG-F01's two provisions get confused with each other.
"""

from __future__ import annotations

import unittest

from app.harness.contradictions import find_contradictions, format_contradictions


def _hit(filename: str, text: str, page: int = -1) -> dict:
    return {"filename": filename, "text": text, "page_number": page}


class LabelValueExtractionTest(unittest.TestCase):
    def test_label_is_the_whole_line_prefix_not_the_last_word(self):
        hits = [
            _hit("Bilanz.pdf", "Steuerrueckstellungen gesamt 73.000,00 EUR"),
            _hit("Bilanz.pdf", "Gewerbesteuer-Rueckstellung 48.000,00 EUR"),
        ]
        # Two DIFFERENT labels — not a contradiction. A last-word extractor
        # would reduce the first to "gesamt" and still not collide, but on
        # "Rueckstellung Steuer 73.000" / "Rueckstellung Gewerbe 48.000" it
        # would produce a false match. Nothing may be reported here.
        self.assertEqual(find_contradictions(hits), [])

    def test_same_label_different_values_is_reported(self):
        hits = [
            _hit("Jahresabschluss.pdf", "Vorauszahlungen 0"),
            _hit("SAP-Export.pdf", "Vorauszahlungen 104.250,00 EUR"),
        ]
        found = find_contradictions(hits)
        self.assertEqual(len(found), 1)
        self.assertEqual(len(found[0].occurrences), 2)

    def test_german_inflection_folds_to_one_label(self):
        hits = [
            _hit("a.pdf", "Vorauszahlung 0"),
            _hit("b.pdf", "Vorauszahlungen 104.250"),
        ]
        self.assertEqual(len(find_contradictions(hits)), 1)

    def test_same_figure_written_two_ways_is_not_a_contradiction(self):
        hits = [
            _hit("a.pdf", "Vorauszahlungen 104.250"),
            _hit("b.pdf", "Vorauszahlungen 104.250,00 EUR"),
        ]
        self.assertEqual(find_contradictions(hits), [])

    def test_every_occurrence_is_kept_not_only_the_first_two(self):
        hits = [
            _hit("q1.pdf", "Vorauszahlungen 104.250"),
            _hit("q2.pdf", "Vorauszahlungen 95.000"),
            _hit("q3.pdf", "Vorauszahlungen 0"),
            _hit("q4.pdf", "Vorauszahlungen 128.500"),
        ]
        found = find_contradictions(hits)
        self.assertEqual(len(found), 1)
        self.assertEqual(len(found[0].occurrences), 4)

    def test_a_line_with_several_numbers_is_table_data_not_a_label(self):
        # "Musterstadt | 400% | 60,00%" carries no single value for its label.
        # Pairing the row header with each number in turn invents readings.
        hits = [
            _hit("hebesatz.pdf", "Musterstadt 400 60,00"),
            _hit("hebesatz.pdf", "Musterstadt 410 40,00"),
        ]
        self.assertEqual(find_contradictions(hits), [])

    def test_a_year_inside_the_label_does_not_disqualify_the_line(self):
        # "Vorauszahlungen 2024 104.250" is an ordinary balance-sheet line.
        # Counting the year as a second value would skip it and miss the
        # conflict entirely — a silent miss, which is what F05 is about.
        hits = [
            _hit("a.pdf", "Vorauszahlungen 2024 104.250"),
            _hit("b.pdf", "Vorauszahlungen 2024 0"),
        ]
        found = find_contradictions(hits)
        self.assertEqual(len(found), 1)
        self.assertIn("2024", found[0].label)

    def test_a_year_in_the_value_position_is_still_the_value(self):
        # Only a year BEFORE the figure is absorbed into the label. A line
        # ending in a year has that year as its value, not as a caption.
        hits = [
            _hit("a.pdf", "Wirtschaftsjahr 2024"),
            _hit("b.pdf", "Wirtschaftsjahr 2023"),
        ]
        self.assertEqual(len(find_contradictions(hits)), 1)

    def test_a_sentence_ending_in_a_number_is_not_a_label(self):
        long_line = (
            "Die Gesellschaft hat im Wirtschaftsjahr nach Angaben der "
            "Geschaeftsfuehrung insgesamt gezahlt 1.000"
        )
        hits = [_hit("a.pdf", long_line), _hit("b.pdf", long_line.replace("1.000", "2.000"))]
        self.assertEqual(find_contradictions(hits), [])

    def test_a_label_appearing_once_is_not_a_contradiction(self):
        hits = [_hit("a.pdf", "Vorauszahlungen 104.250")]
        self.assertEqual(find_contradictions(hits), [])

    def test_the_same_value_repeated_is_not_a_contradiction(self):
        hits = [
            _hit("a.pdf", "Vorauszahlungen 104.250"),
            _hit("b.pdf", "Vorauszahlungen 104.250"),
        ]
        self.assertEqual(find_contradictions(hits), [])


class GermanNumberReadingTest(unittest.TestCase):
    def test_dot_before_three_digits_is_a_thousands_separator(self):
        hits = [
            _hit("a.pdf", "Betrag 48.000"),
            _hit("b.pdf", "Betrag 48000"),
        ]
        self.assertEqual(find_contradictions(hits), [])

    def test_comma_is_the_decimal_separator(self):
        hits = [
            _hit("a.pdf", "Quote 1,5"),
            _hit("b.pdf", "Quote 1,50"),
        ]
        self.assertEqual(find_contradictions(hits), [])

    def test_a_dot_decimal_is_not_read_as_thousands(self):
        # An SAP export writes 1.5 meaning one and a half. Reading it as 15
        # would make two different figures look equal and hide a real conflict.
        hits = [
            _hit("a.pdf", "Quote 1.5"),
            _hit("b.pdf", "Quote 15"),
        ]
        self.assertEqual(len(find_contradictions(hits)), 1)


class ReportTest(unittest.TestCase):
    def test_report_names_every_source_and_asserts_nothing(self):
        hits = [
            _hit("Jahresabschluss.pdf", "Vorauszahlungen 0", page=4),
            _hit("SAP-Export.pdf", "Vorauszahlungen 104.250,00 EUR", page=2),
        ]
        text = format_contradictions(find_contradictions(hits))
        self.assertIn("Jahresabschluss.pdf", text)
        self.assertIn("SAP-Export.pdf", text)
        self.assertIn("Seite 4", text)
        self.assertIn("104.250,00", text)
        self.assertIn("0", text)
        # It must never rank, prefer, or pick. The user decides; the model lists.
        for verboten in ("richtig", "korrekt", "vermutlich", "wahrscheinlich"):
            self.assertNotIn(verboten, text.lower())

    def test_empty_input_yields_no_block_at_all(self):
        self.assertEqual(format_contradictions([]), "")

    def test_report_is_bounded_so_it_cannot_eat_the_context_window(self):
        # 40 labels x 6 values each. num_ctx is 8192 and the system prompt
        # already spends 2634 of it; an unbounded block silently truncates
        # the question instead of the warning.
        hits = []
        for label in range(40):
            name = "Posten" + chr(ord("A") + label // 26) + chr(ord("A") + label % 26)
            for value in range(6):
                hits.append(_hit(f"d{value}.pdf", f"{name} {value + 1}.000"))
        text = format_contradictions(find_contradictions(hits))
        self.assertLess(len(text), 2000)
        self.assertIn("weitere", text)


class ShippingPathTest(unittest.TestCase):
    """The point of F05: the detector has to sit on the path the user uses.

    ``rag_agent`` already had one, and it changed nothing for her, because
    ``App.tsx`` returns ``<HarnessView>`` and the tabbed shell that calls
    ``rag_agent`` is behind ``?dev=1``. A detector nobody reaches is not a fix.
    """

    def _search(self, hits: list[dict]):
        from unittest import mock

        from app.harness import tools
        from app.harness.facts import FactStore

        service = mock.Mock()
        service.search.return_value = hits
        with mock.patch.object(tools, "get_knowledge_service", return_value=service), \
             mock.patch.object(tools, "_follow_references", return_value=("", [], [])):
            return tools.documents_search(
                {"query": "Gibt es Vorauszahlungen?"},
                tools.ToolContext(project_id="muster-gmbh", store=FactStore()),
            )

    def test_documents_search_carries_the_warning(self):
        result = self._search([
            _hit("Jahresabschluss.pdf", "Vorauszahlungen 0", page=4),
            _hit("SAP-Export.pdf", "Vorauszahlungen 104.250,00 EUR", page=2),
        ])
        self.assertIn("ACHTUNG", result.text_de)
        self.assertIn("Jahresabschluss.pdf", result.text_de)
        self.assertIn("SAP-Export.pdf", result.text_de)
        self.assertEqual("warn", result.tick)
        self.assertIn("abweichenden Werten", result.trace_de)

    def test_a_clean_result_gains_no_block_and_stays_ok(self):
        result = self._search([_hit("Bilanz.pdf", "Vorauszahlungen 104.250", page=1)])
        self.assertNotIn("ACHTUNG", result.text_de)
        self.assertEqual("ok", result.tick)


if __name__ == "__main__":
    unittest.main()
