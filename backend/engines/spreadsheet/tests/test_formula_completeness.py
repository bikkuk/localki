"""Task 2.4 acceptance: formula completeness first-class (PROJECT.md 5, Phase 2).

Pre-2.4 defect (ex schema_discovery.py:5249-5260): one sheet over the global
FORMULA_LOAD_ROW_CAP silently disabled formula capture for EVERY sheet of the
workbook (wb_formulas=None), nothing was persisted about it, and neither
/health nor the answers mentioned it — "formula explanation missing/claims no
formula on a large sheet".

2.4 contract:
  - Per-sheet formula capture state COMPLETE|PARTIAL|NOT_LOADED persisted in
    the file-scoped ``sheet_formula_status`` table (swaps with 2.2).
  - An over-cap sheet still gets formulas captured up to the cap (PARTIAL);
    other sheets are unaffected (COMPLETE).
  - Health report surfaces formula_status/formula_status_reason per sheet.
  - Formula-dependent answers (FORMULA_EXPLANATION route) on non-COMPLETE
    sheets carry a German warning; plain value queries keep working.
  - openpyxl formula-load failure no longer kills the ingest: values ingest,
    sheets are NOT_LOADED.

Runs fully offline: Ollama, Chroma, the SQL LLM, the explanation LLM and the
formulas evaluation library are patched out.
"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import Workbook

from engines.spreadsheet import answerer
from engines.spreadsheet import engine_config
from engines.spreadsheet import formulas as formula_pipeline
from engines.spreadsheet import query as text_to_sql
from engines.spreadsheet import snapshot

BIG_SHEET = "Daten"          # 12 rows > cap 6 -> PARTIAL
SMALL_SHEET = "Berechnung"   # 4 rows < cap 6 -> COMPLETE
FORMULA_ROW_CAP = 6
BIG_DATA_ROWS = 11           # rows 2..12, Betrag = 1..11
EXPECTED_SUM = float(sum(range(1, BIG_DATA_ROWS + 1)))
SMALL_FORMULA_REF = "B4"
SMALL_FORMULA = "=SUM(B2:B3)"
VALUE_QUESTION = f"Was ist die Summe der Betrag im Blatt {BIG_SHEET}?"
FORMULA_QUESTION_BIG = f"Was berechnet die Zelle C2 im Blatt {BIG_SHEET}?"
FORMULA_QUESTION_SMALL = f"Was berechnet die Zelle {SMALL_FORMULA_REF} im Blatt {SMALL_SHEET}?"
STUB_EXPLANATION = "Die Formel verdoppelt den Betrag der Zeile."


class _RejectedSqlLlm:
    """Returns aliased SQL the strict shape parser rejects (forces rebuild)."""

    def __init__(self, table_name: str) -> None:
        self._sql = f'SELECT SUM(s."Betrag") FROM "{table_name}" s'

    def invoke(self, _prompt: str) -> str:
        return self._sql


class _StubExplanationLlm:
    def invoke(self, _prompt: str) -> str:
        return STUB_EXPLANATION


def _write_workbook(target: Path) -> None:
    wb = Workbook()
    ws_big = wb.active
    ws_big.title = BIG_SHEET
    ws_big.append(["Posten", "Betrag", "Notiz"])
    for i in range(1, BIG_DATA_ROWS + 1):
        ws_big.append([f"P{i}", i, None])
        ws_big.cell(row=i + 1, column=3).value = f"=B{i + 1}*2"
    ws_small = wb.create_sheet(SMALL_SHEET)
    ws_small.append(["Position", "Wert"])
    ws_small.append(["A", 10])
    ws_small.append(["B", 20])
    ws_small[SMALL_FORMULA_REF] = SMALL_FORMULA
    wb.save(target)
    wb.close()


class FormulaCompletenessTest(unittest.TestCase):
    """Acceptance test for trust repair 2.4."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "schema_store.db"
        engine_config.reset_configuration()
        self.addCleanup(engine_config.reset_configuration)
        engine_config.configure(
            engine_db_path=str(self.db_path),
            engine_chroma_dir=str(self.tmp_path / "chroma"),
            engine_log_dir=str(self.tmp_path / "logs"),
            formula_row_cap=FORMULA_ROW_CAP,
        )
        self.xlsx_path = self.tmp_path / "formel_test.xlsx"
        _write_workbook(self.xlsx_path)
        self.big_table_name = snapshot.sanitize_table_name(
            self.xlsx_path.name, BIG_SHEET, str(self.xlsx_path.resolve())
        )

    # -- helpers ------------------------------------------------------------

    def _ingest(self) -> dict:
        with (
            patch.object(snapshot, "ollama_available", return_value=False),
            patch.object(snapshot, "get_chroma_client", side_effect=RuntimeError("offline test")),
        ):
            return snapshot.discover_schema(str(self.xlsx_path))

    def _query(self, question: str = VALUE_QUESTION) -> dict:
        with (
            patch.object(text_to_sql, "get_sql_llm", return_value=_RejectedSqlLlm(self.big_table_name)),
            patch.object(text_to_sql, "get_embedding_model", side_effect=RuntimeError("offline test")),
        ):
            return text_to_sql.query_excel_data(question, self.xlsx_path.name)

    def _ask_formula(self, question: str) -> dict:
        classification = {
            "route": "FORMULA_EXPLANATION",
            "confidence": 0.99,
            "has_numeric_element": False,
            "clarification_needed": False,
            "clarification_question": None,
        }
        with (
            patch.object(answerer, "classify_query", return_value=classification),
            patch.object(formula_pipeline, "get_explanation_llm", return_value=_StubExplanationLlm()),
            patch.object(formula_pipeline, "try_evaluate_formula", return_value=(None, "failed")),
        ):
            return answerer.ask(question, self.xlsx_path.name)

    def _formula_status_rows(self) -> dict[str, tuple]:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT sheet_name, status, reason_de, formula_cell_count, "
                "rows_scanned, row_count_seen, formula_row_cap "
                "FROM sheet_formula_status"
            ).fetchall()
        finally:
            conn.close()
        return {row[0]: row for row in rows}

    def _captured_formulas(self, sheet_name: str) -> dict[str, str]:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT cell_ref, formula_text FROM workbook_cells "
                "WHERE sheet_name = ? AND formula_text != ''",
                (sheet_name,),
            ).fetchall()
        finally:
            conn.close()
        return {row[0]: row[1] for row in rows}

    def _health_entries(self) -> dict[str, dict]:
        report = snapshot.build_health_report(None, self.xlsx_path.name)
        return {item["sheet_name"]: item for item in report}

    # -- acceptance: per-sheet capture, no workbook-wide poisoning ------------

    def test_oversized_sheet_no_longer_poisons_other_sheets(self) -> None:
        self._ingest()

        small = self._captured_formulas(SMALL_SHEET)
        self.assertEqual(
            small.get(SMALL_FORMULA_REF),
            SMALL_FORMULA,
            f"Formel des kleinen Blatts fehlt (Workbook-weiter Skip): {small}",
        )

        big = self._captured_formulas(BIG_SHEET)
        expected_partial = {f"C{row}": f"=B{row}*2" for row in range(2, FORMULA_ROW_CAP + 1)}
        self.assertEqual(big, expected_partial)

        status = self._formula_status_rows()
        self.assertEqual(status[SMALL_SHEET][1], "COMPLETE")
        self.assertEqual(status[SMALL_SHEET][2], "")
        self.assertEqual(status[SMALL_SHEET][3], 1)

        big_status = status[BIG_SHEET]
        self.assertEqual(big_status[1], "PARTIAL")
        self.assertIn("Formel", big_status[2])
        self.assertIn("erneut importier", big_status[2])
        self.assertEqual(big_status[3], len(expected_partial))
        self.assertEqual(big_status[4], FORMULA_ROW_CAP)   # rows_scanned
        self.assertEqual(big_status[5], BIG_DATA_ROWS + 1)  # real row count seen
        self.assertEqual(big_status[6], FORMULA_ROW_CAP)   # cap in effect

    def test_uncapped_full_ingest_captures_trailing_formula_cells(self) -> None:
        """Formula-only cells beyond the cached-value extent survive (full mode).

        openpyxl-written files carry no cached values for formula cells;
        calamine trims such trailing rows, so the value loop alone would lose
        e.g. a SUM row under the data while the sheet claims COMPLETE.
        """
        engine_config.configure(formula_row_cap=0)  # 0 -> unlimited -> full load
        self._ingest()

        small = self._captured_formulas(SMALL_SHEET)
        self.assertEqual(small.get(SMALL_FORMULA_REF), SMALL_FORMULA, small)

        big = self._captured_formulas(BIG_SHEET)
        expected_all = {f"C{row}": f"=B{row}*2" for row in range(2, BIG_DATA_ROWS + 2)}
        self.assertEqual(big, expected_all)

        status = self._formula_status_rows()
        self.assertEqual(status[SMALL_SHEET][1], "COMPLETE")
        self.assertEqual(status[SMALL_SHEET][3], 1)
        self.assertEqual(status[BIG_SHEET][1], "COMPLETE")
        self.assertEqual(status[BIG_SHEET][3], len(expected_all))

    # -- acceptance: health surfaces the state --------------------------------

    def test_health_report_shows_formula_state(self) -> None:
        self._ingest()
        entries = self._health_entries()

        self.assertEqual(entries[BIG_SHEET]["formula_status"], "PARTIAL")
        self.assertTrue(entries[BIG_SHEET]["formula_status_reason"])
        self.assertEqual(entries[SMALL_SHEET]["formula_status"], "COMPLETE")
        self.assertEqual(entries[SMALL_SHEET]["formula_status_reason"], "")

        from app.api.routes.spreadsheet import _sheet_health_items

        items = {item.sheet_name: item for item in _sheet_health_items(list(entries.values()))}
        self.assertEqual(items[BIG_SHEET].formula_status, "PARTIAL")
        self.assertTrue(items[BIG_SHEET].formula_status_reason)
        self.assertEqual(items[SMALL_SHEET].formula_status, "COMPLETE")

    # -- acceptance: formula-dependent answers warn ---------------------------

    def test_formula_explanation_warns_on_partial_sheet(self) -> None:
        self._ingest()
        result = self._ask_formula(FORMULA_QUESTION_BIG)

        self.assertIn(STUB_EXPLANATION, str(result.get("answer")))
        self.assertEqual(result.get("formula_status"), "PARTIAL")
        answer_text = str(result.get("answer"))
        self.assertIn("teilweise", answer_text.casefold())
        self.assertIn("erneut importier", answer_text.casefold())

        from app.api.routes.spreadsheet import _map_answer

        response = _map_answer(result)
        self.assertEqual(response.status, "UNVERIFIED")
        self.assertTrue(
            any("formel" in warning.casefold() for warning in response.warnings),
            f"Formel-Warnung fehlt in Route-Warnings: {response.warnings}",
        )

    def test_formula_explanation_clean_on_complete_sheet(self) -> None:
        self._ingest()
        result = self._ask_formula(FORMULA_QUESTION_SMALL)

        self.assertIn(STUB_EXPLANATION, str(result.get("answer")))
        self.assertNotIn("teilweise", str(result.get("answer")).casefold())
        self.assertNotIn("nicht erfasst", str(result.get("answer")).casefold())
        self.assertEqual(result.get("formula_status", "COMPLETE"), "COMPLETE")

    # -- acceptance: plain value queries keep working --------------------------

    def test_plain_value_query_still_works_on_partial_sheet(self) -> None:
        self._ingest()
        result = self._query()

        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(result["selected_sheet"], BIG_SHEET)
        self.assertEqual(result["result_rows"][0]["total_value"], EXPECTED_SUM)
        self.assertFalse(result.get("refusal_answer_german"))

    # -- acceptance: formula load failure -> NOT_LOADED, values survive --------

    def test_formula_load_failure_marks_not_loaded_and_values_ingest(self) -> None:
        real_load_workbook = snapshot.openpyxl.load_workbook
        with patch.object(
            snapshot.openpyxl,
            "load_workbook",
            side_effect=RuntimeError("openpyxl kaputt (Testfehler)"),
        ):
            summary = self._ingest()
        snapshot.openpyxl.load_workbook = real_load_workbook

        self.assertEqual(summary.get("incomplete_sheets"), {})

        status = self._formula_status_rows()
        for sheet_name in (BIG_SHEET, SMALL_SHEET):
            self.assertEqual(status[sheet_name][1], "NOT_LOADED", status)
            self.assertIn("konnten nicht geladen werden", status[sheet_name][2])

        entries = self._health_entries()
        self.assertEqual(entries[BIG_SHEET]["formula_status"], "NOT_LOADED")

        result = self._query()
        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(result["result_rows"][0]["total_value"], EXPECTED_SUM)

    # -- acceptance: pre-2.4 ingest reports NOT_LOADED with re-ingest hint ------

    def test_pre_24_ingest_reports_not_loaded(self) -> None:
        self._ingest()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DELETE FROM sheet_formula_status")
            conn.commit()
        finally:
            conn.close()

        entries = self._health_entries()
        self.assertEqual(entries[SMALL_SHEET]["formula_status"], "NOT_LOADED")
        self.assertIn("erneut importier", entries[SMALL_SHEET]["formula_status_reason"])

        result = self._ask_formula(FORMULA_QUESTION_SMALL)
        self.assertEqual(result.get("formula_status"), "NOT_LOADED")
        self.assertIn("nicht erfasst", str(result.get("answer")).casefold())

    # -- config resolution ------------------------------------------------------

    def test_formula_row_cap_resolution(self) -> None:
        engine_config.configure(formula_row_cap=None)
        self.assertEqual(engine_config.get_formula_row_cap(), 10000)
        engine_config.configure(formula_row_cap=6)
        self.assertEqual(engine_config.get_formula_row_cap(), 6)
        engine_config.configure(formula_row_cap=0)
        self.assertIsNone(engine_config.get_formula_row_cap())
        engine_config.configure(formula_row_cap=None)
        with patch.dict("os.environ", {"LOCALKI_FORMULA_ROW_CAP": "750"}):
            self.assertEqual(engine_config.get_formula_row_cap(), 750)


if __name__ == "__main__":
    unittest.main()
