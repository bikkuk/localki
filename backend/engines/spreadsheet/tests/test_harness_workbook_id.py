"""A sheet name is not a workbook id, and the refusal has to say which is which.

Found in the pilot dry run on 2026-08-04. the checklist tells the user to
phrase her first three questions as "Wie hoch ist ... im Blatt <Name>?", so the
model sees a sheet name and passes it as ``workbook_id``. The id then fails a
filename-suffix check meant for uploads, and what reached the screen was:

    Die Arbeitsmappe "Belege_OCR" ist nicht im unterstuetzten Format. Bitte
    stellen Sie sicher, dass es sich um eine Excel-Datei handelt (.xlsx/.xls).

The user would go looking for a broken file. Nothing is broken — she named a sheet,
and the workbook is sitting right there. The engine never ran, so no figure was
at risk; the cost is a wrong diagnosis on question 1 of the pilot.

The refusal must therefore do two things the old one could not: say that the
name is a SHEET, and name the workbook to use instead, so the harness can
correct itself on the next tool call rather than handing the user a dead end.
"""

from __future__ import annotations

import unittest
from unittest import mock

from app.harness import tools
from app.harness.facts import FactStore
from app.harness.tools import ToolContext


def _ctx() -> ToolContext:
    return ToolContext(project_id="muster-gmbh", store=FactStore())


class WorkbookIdRefusalTest(unittest.TestCase):
    def setUp(self):
        self.workbooks = ["messy_german_tax_test_bundle.xlsx"]
        self.sheets = {"messy_german_tax_test_bundle.xlsx":
                       ["Belege_OCR", "ESt_2024_messy", "Kontenabgleich"]}
        patch_wb = mock.patch.object(tools, "_known_workbooks",
                                     side_effect=lambda _p: list(self.workbooks))
        patch_sh = mock.patch.object(tools, "_sheet_names",
                                     side_effect=lambda _p, wb: list(self.sheets.get(wb, [])))
        patch_wb.start(); patch_sh.start()
        self.addCleanup(patch_wb.stop); self.addCleanup(patch_sh.stop)

    def test_an_unambiguous_sheet_name_is_resolved_to_its_workbook(self):
        # Exactly one workbook holds it, so there is nothing for the user to
        # decide. Bouncing here produced a dead end in the dry run: the model
        # relayed the retry instruction to HER instead of retrying itself.
        with mock.patch.object(tools, "query_workbook") as engine:
            engine.return_value = mock.Mock(
                status="REFUSED", answer_de="Kein Wert.", warnings=[], value=None)
            result = tools.query(
                {"workbook_id": "Belege_OCR", "question_de": "Summe?"}, _ctx())
        request = engine.call_args[0][1]
        self.assertEqual("messy_german_tax_test_bundle.xlsx", request.workbook_id)
        # Never silent: the substitution appears in the line the user reads.
        self.assertIn("Belege_OCR", result.trace_de)
        self.assertIn("messy_german_tax_test_bundle.xlsx", result.trace_de)

    def test_no_answer_ever_blames_the_file_format(self):
        # ".xls" on its own is not the tell — it occurs inside the workbook's
        # own filename. What must be gone is the claim about the FORMAT.
        self.workbooks = ["a.xlsx"]
        self.sheets = {"a.xlsx": []}
        with mock.patch.object(tools, "query_workbook"):
            result = tools.query(
                {"workbook_id": "Belege_OCR", "question_de": "Summe?"}, _ctx())
        self.assertNotIn("Format", result.text_de)
        self.assertNotIn("(.xlsx/.xls)", result.text_de)
        self.assertNotIn("Excel-Datei", result.text_de)

    def test_an_unknown_name_lists_what_there_is(self):
        with mock.patch.object(tools, "query_workbook") as engine:
            result = tools.query(
                {"workbook_id": "Bilanz_2019.xlsx", "question_de": "Summe?"}, _ctx())
        engine.assert_not_called()
        self.assertIn("messy_german_tax_test_bundle.xlsx", result.text_de)
        self.assertEqual("warn", result.tick)

    def test_a_real_workbook_id_still_reaches_the_engine(self):
        with mock.patch.object(tools, "query_workbook") as engine:
            engine.return_value = mock.Mock(
                status="REFUSED", answer_de="Kein Wert.", warnings=[], value=None)
            tools.query({"workbook_id": "messy_german_tax_test_bundle.xlsx",
                         "question_de": "Summe?"}, _ctx())
        engine.assert_called_once()

    def test_with_nothing_listed_the_engine_stays_the_authority(self):
        # A directory listing must not get to veto the engine. If it lists
        # nothing, hand the call through and let the engine answer or refuse —
        # a listing that disagreed with the engine would otherwise block a
        # legitimate query, which is a worse failure than a clumsy message.
        self.workbooks = []
        with mock.patch.object(tools, "query_workbook") as engine:
            engine.return_value = mock.Mock(
                status="REFUSED", answer_de="Kein Wert.", warnings=[], value=None)
            tools.query({"workbook_id": "irgendwas", "question_de": "Summe?"}, _ctx())
        engine.assert_called_once()

    def test_a_sheet_name_that_is_ambiguous_names_every_candidate(self):
        self.workbooks = ["a.xlsx", "b.xlsx"]
        self.sheets = {"a.xlsx": ["Bilanz"], "b.xlsx": ["Bilanz"]}
        with mock.patch.object(tools, "query_workbook") as engine:
            result = tools.query({"workbook_id": "Bilanz", "question_de": "Summe?"}, _ctx())
        engine.assert_not_called()
        self.assertIn("a.xlsx", result.text_de)
        self.assertIn("b.xlsx", result.text_de)

    def test_the_refusal_never_invites_a_figure(self):
        # Rule 1 still applies while the tool is refusing: no digits may be
        # spoken about a workbook the engine never opened.
        with mock.patch.object(tools, "query_workbook"):
            result = tools.query(
                {"workbook_id": "Belege_OCR", "question_de": "Summe?"}, _ctx())
        self.assertIn("KEINE Zahl", result.text_de)



class CrossSheetEvidenceTest(unittest.TestCase):
    """A cited cell must belong to the sheet the answer names (§6.14).

    Found in the pilot rehearsal 2026-08-04: an aggregate drew rows from two
    sheets, the fact was labelled with the single ``selected_sheet``, and the
    citation read "Summary_Mixed B4, K32, K144" — while K32 and K144 live in
    ESt_2024_messy and hold 6.893,29 and 4.059,03, not 180. The user opening K32 in
    Summary_Mixed, exactly as the checklist instructs, finds nothing.
    """

    def _query(self, evidence, selected):
        from unittest import mock

        from app.api.routes.spreadsheet import EvidenceItem, QueryResponse
        from app.harness import tools
        from app.harness.facts import FactStore

        response = QueryResponse(
            status="VERIFIED", answer_de="x", value=180.0,
            evidence=[EvidenceItem(sheet=s, cell_ref=c) for s, c in evidence],
            warnings=[], route_used="SQL_AGGREGATION", selected_sheet=selected,
            sql="SELECT 1")
        with mock.patch.object(tools, "_known_workbooks", return_value=["m.xlsx"]), \
             mock.patch.object(tools, "query_workbook", return_value=response):
            result = tools.query({"workbook_id": "m.xlsx", "question_de": "?"},
                                 tools.ToolContext(project_id="p", store=FactStore()))
        return result.facts[0].source

    def test_cells_from_several_sheets_each_carry_their_own(self):
        source = self._query(
            [("Summary_Mixed", "B4"), ("ESt_2024_messy", "K32"),
             ("ESt_2024_messy", "K144")], "Summary_Mixed")
        self.assertIn("ESt_2024_messy!K32", source.cells)
        self.assertIn("Summary_Mixed!B4", source.cells)
        # The single-sheet claim is what made the citation a lie.
        self.assertIn("ESt_2024_messy", source.sheet)
        self.assertIn("Summary_Mixed", source.sheet)

    def test_a_single_sheet_answer_is_unchanged(self):
        source = self._query([("Belege_OCR", "E52"), ("Belege_OCR", "E61")], "Belege_OCR")
        self.assertEqual(("E52", "E61"), source.cells)
        self.assertEqual("Belege_OCR", source.sheet)

if __name__ == "__main__":
    unittest.main()
