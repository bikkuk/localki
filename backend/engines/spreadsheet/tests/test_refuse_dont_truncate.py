"""Task 2.1 acceptance: refuse-don't-truncate (PROJECT.md 5, Phase 2).

A workbook larger than the old silent caps (SCHEMA_SAMPLING_ROW_CAP=2000,
nrows=2000, large-file fast path at 1000 rows) must either be ingested fully
(default: no cap) or - when a row cap is configured lower - be marked
INCOMPLETE per sheet, with every query touching that sheet refused with a
German explanation. There is no middle state and never a partial sum.

Runs fully offline: Ollama and Chroma are patched out; the SQL LLM returns a
shape-rejected statement so the deterministic aggregation rebuild (6.14)
must produce the exact sum over the real ingested table.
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
from engines.spreadsheet import query as text_to_sql
from engines.spreadsheet import snapshot

ROW_COUNT = 2501  # above every legacy cap/threshold
EXPECTED_SUM = float(ROW_COUNT * (ROW_COUNT + 1) // 2)  # Betrag = 1..2501
QUESTION = "Was ist die Summe der Betrag im Blatt Daten?"
SHEET = "Daten"


class _RejectedSqlLlm:
    """Returns aliased SQL the strict shape parser rejects (forces rebuild)."""

    def __init__(self, table_name: str) -> None:
        self._sql = f'SELECT SUM(s."Betrag") FROM "{table_name}" s'

    def invoke(self, _prompt: str) -> str:
        return self._sql


def _write_workbook(target: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.append(["Posten", "Betrag"])
    for i in range(1, ROW_COUNT + 1):
        ws.append([i, i])
    wb.save(target)
    wb.close()


class RefuseDontTruncateTest(unittest.TestCase):
    """Acceptance test for trust repair 2.1."""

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
        )
        self.xlsx_path = self.tmp_path / "trunc_test.xlsx"
        _write_workbook(self.xlsx_path)
        self.table_name = snapshot.sanitize_table_name(
            self.xlsx_path.name, SHEET, str(self.xlsx_path.resolve())
        )

    # -- helpers ------------------------------------------------------------

    def _ingest(self) -> dict:
        with (
            patch.object(snapshot, "ollama_available", return_value=False),
            patch.object(snapshot, "get_chroma_client", side_effect=RuntimeError("offline test")),
        ):
            return snapshot.discover_schema(str(self.xlsx_path))

    def _query(self, question: str = QUESTION) -> dict:
        with (
            patch.object(text_to_sql, "get_sql_llm", return_value=_RejectedSqlLlm(self.table_name)),
            patch.object(text_to_sql, "get_embedding_model", side_effect=RuntimeError("offline test")),
        ):
            return text_to_sql.query_excel_data(question, self.xlsx_path.name)

    def _ask(self, question: str = QUESTION) -> dict:
        classification = {
            "route": "SQL_AGGREGATION",
            "confidence": 0.99,
            "has_numeric_element": True,
            "clarification_needed": False,
            "clarification_question": None,
        }
        with (
            patch.object(answerer, "classify_query", return_value=classification),
            patch.object(text_to_sql, "get_sql_llm", return_value=_RejectedSqlLlm(self.table_name)),
            patch.object(text_to_sql, "get_embedding_model", side_effect=RuntimeError("offline test")),
        ):
            return answerer.ask(question, self.xlsx_path.name)

    def _health_entry(self) -> dict:
        report = snapshot.build_health_report(None, self.xlsx_path.name)
        entries = {item["sheet_name"]: item for item in report}
        self.assertIn(SHEET, entries, f"Blatt fehlt im Health-Report: {report}")
        return entries[SHEET]

    # -- acceptance: default = full ingest ----------------------------------

    def test_default_ingest_is_complete_and_sum_is_exact(self) -> None:
        summary = self._ingest()

        self.assertEqual(summary.get("incomplete_sheets"), {})
        self.assertEqual(summary["total_rows"], ROW_COUNT)

        health = self._health_entry()
        self.assertEqual(health["ingest_status"], "COMPLETE")
        self.assertEqual(health["row_count_ingested"], ROW_COUNT)

        result = self._query()
        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(result["selected_sheet"], SHEET)
        self.assertEqual(result["result_rows"][0]["total_value"], EXPECTED_SUM)

    # -- acceptance: cap configured lower = refuse, never partial ------------

    def test_capped_ingest_marks_incomplete_and_query_refuses(self) -> None:
        engine_config.configure(schema_row_cap=1000)
        self.assertEqual(engine_config.get_schema_row_cap(), 1000)

        summary = self._ingest()
        self.assertIn(SHEET, summary.get("incomplete_sheets", {}))

        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT status, row_cap FROM sheet_ingest_status WHERE sheet_name = ?",
                (SHEET,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row, "sheet_ingest_status Eintrag fehlt")
        self.assertEqual(row[0], "INCOMPLETE")
        self.assertEqual(row[1], 1000)

        health = self._health_entry()
        self.assertEqual(health["ingest_status"], "INCOMPLETE")
        self.assertTrue(health.get("ingest_status_reason"))

        result = self._query()
        self.assertFalse(result["success"])
        self.assertEqual(result["result_rows"], [])
        self.assertIsNone(result["sql_generated"])
        self.assertIn(SHEET, str(result["error"]))
        self.assertIn("unvollst", str(result["error"]).casefold())
        self.assertTrue(result.get("refusal_answer_german"))

    def test_capped_query_maps_to_refused_status(self) -> None:
        from app.api.routes.spreadsheet import _map_answer

        engine_config.configure(schema_row_cap=1000)
        self._ingest()

        ask_result = self._ask()
        response = _map_answer(ask_result)

        self.assertEqual(response.status, "REFUSED")
        self.assertIsNone(response.value)
        self.assertEqual(response.evidence, [])
        self.assertIn("unvollst", response.answer_de.casefold())

    # -- config resolution ----------------------------------------------------

    def test_schema_row_cap_resolution(self) -> None:
        self.assertIsNone(engine_config.get_schema_row_cap())
        engine_config.configure(schema_row_cap=500)
        self.assertEqual(engine_config.get_schema_row_cap(), 500)
        engine_config.configure(schema_row_cap=None)
        with patch.dict("os.environ", {"LOCALKI_SCHEMA_ROW_CAP": "750"}):
            self.assertEqual(engine_config.get_schema_row_cap(), 750)


if __name__ == "__main__":
    unittest.main()
