"""Task 2.3 acceptance: persisted real cell coordinates (PROJECT.md 5, Phase 2).

Cited cells must come from coordinates persisted at ingest time, never from
rowid arithmetic over the compacted data table (ex ``text_to_sql.py:1750-1768``).
The fixture workbook has blank rows between the header and the data plus a
blank row inside the data, so the data-table row positions and the real Excel
rows diverge. It also contains the same value twice (B4 == B7), which made the
old reconstruction cite a *wrong but value-matching* cell.

Ground truth is always re-derived from the workbook via openpyxl in the test
(round-trip check), never hardcoded against the ingest output. Runs fully
offline: Ollama and Chroma are patched out like in the 2.1/2.2 acceptance
tests; the canonical-facts shortcut is patched to None so the generated-SQL
citation path (the repaired one) is the path under test.
"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from engines.spreadsheet import engine_config
from engines.spreadsheet import query as text_to_sql
from engines.spreadsheet import snapshot

SHEET = "Daten"

# Excel row -> (Kategorie, Betrag). Rows 2, 3 and 6 stay blank on purpose:
# rows 2-3 sit between header and data (work-order scenario), row 6 sits
# inside the data so the compacted table diverges from the Excel rows.
DATA_ROWS = {
    4: ("Miete", 1200),
    5: ("Software", 450),
    7: ("Versicherung", 1200),  # duplicate of B4 - the wrong-cell trap
    8: ("Buero", 300),
}

LOOKUP_CATEGORY = "Versicherung"
LOOKUP_QUESTION = f"Welcher Betrag steht fuer {LOOKUP_CATEGORY} im Blatt {SHEET}?"
SUM_QUESTION = f"Was ist die Summe der Betrag im Blatt {SHEET}?"
EXPECTED_SUM = float(sum(amount for _, amount in DATA_ROWS.values()))


class _LookupSqlLlm:
    """Returns a clean single-metric lookup the shape parser accepts."""

    def __init__(self, table_name: str) -> None:
        self._sql = (
            f'SELECT "Betrag" FROM "{table_name}" '
            f"WHERE \"Kategorie\" = '{LOOKUP_CATEGORY}'"
        )

    def invoke(self, _prompt: str) -> str:
        return self._sql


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
    ws["A1"] = "Kategorie"
    ws["B1"] = "Betrag"
    for excel_row, (category, amount) in DATA_ROWS.items():
        ws.cell(row=excel_row, column=1, value=category)
        ws.cell(row=excel_row, column=2, value=amount)
    wb.save(target)
    wb.close()


class PersistedCoordinatesTest(unittest.TestCase):
    """Acceptance test for trust repair 2.3."""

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
        self.xlsx_path = self.tmp_path / "coordinates_test.xlsx"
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

    def _query(self, question: str, sql_llm: object) -> dict:
        with (
            patch.object(text_to_sql, "get_sql_llm", return_value=sql_llm),
            patch.object(text_to_sql, "get_embedding_model", side_effect=RuntimeError("offline test")),
            patch.object(text_to_sql, "_query_canonical_facts", return_value=None),
        ):
            result = text_to_sql.query_excel_data(question, self.xlsx_path.name)
        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(result["selected_sheet"], SHEET)
        return result

    def _ground_truth_lookup(self, category: str) -> tuple[str, float]:
        """Openpyxl ground truth: coordinate + value of the Betrag cell."""
        wb = load_workbook(self.xlsx_path)
        try:
            for row in wb[SHEET].iter_rows(min_row=2):
                if row[0].value == category:
                    return row[1].coordinate, float(row[1].value)
        finally:
            wb.close()
        raise AssertionError(f"Kategorie '{category}' nicht im Workbook gefunden")

    def _ground_truth_value_refs(self) -> list[str]:
        """Openpyxl ground truth: coordinates of every non-empty Betrag cell."""
        wb = load_workbook(self.xlsx_path)
        try:
            return [
                row[1].coordinate
                for row in wb[SHEET].iter_rows(min_row=2)
                if row[1].value is not None
            ]
        finally:
            wb.close()

    # -- acceptance: lookup cites the exact real cell -------------------------

    def test_lookup_cites_ground_truth_cell_despite_blank_rows(self) -> None:
        self._ingest()
        expected_ref, expected_value = self._ground_truth_lookup(LOOKUP_CATEGORY)

        result = self._query(LOOKUP_QUESTION, _LookupSqlLlm(self.table_name))
        rows = result["result_rows"]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(float(rows[0]["Betrag"]), expected_value)

        # The cited cell must be the real coordinate, not a reconstruction.
        self.assertEqual(rows[0].get("source_cell_ref"), expected_ref)
        self.assertEqual(rows[0].get("source_cell_refs"), [expected_ref])

        # Round trip: the cited cell really holds the answered value.
        wb = load_workbook(self.xlsx_path)
        try:
            cited_value = wb[SHEET][rows[0]["source_cell_ref"]].value
        finally:
            wb.close()
        self.assertEqual(float(cited_value), float(rows[0]["Betrag"]))

    # -- acceptance: aggregation cites every real summed cell -----------------

    def test_sum_cites_all_real_cells(self) -> None:
        self._ingest()

        result = self._query(SUM_QUESTION, _RejectedSqlLlm(self.table_name))
        rows = result["result_rows"]
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(float(rows[0]["total_value"]), EXPECTED_SUM)

        expected_refs = self._ground_truth_value_refs()
        self.assertEqual(sorted(rows[0].get("source_cell_refs") or []), sorted(expected_refs))

    # -- contract: coordinates are persisted at ingest time -------------------

    def test_ingest_persists_source_rows_and_column_map(self) -> None:
        self._ingest()

        conn = sqlite3.connect(self.db_path)
        try:
            data_columns = {
                row[1]
                for row in conn.execute(f'PRAGMA table_info("{self.table_name}")').fetchall()
            }
            self.assertIn("__source_row", data_columns, sorted(data_columns))

            stored_rows = [
                int(row[0])
                for row in conn.execute(
                    f'SELECT "__source_row" FROM "{self.table_name}" ORDER BY "__source_row"'
                ).fetchall()
            ]
            self.assertEqual(stored_rows, sorted(DATA_ROWS))

            map_rows = conn.execute(
                """
                SELECT column_name, column_index, column_letter, header_cell_ref, header_row
                FROM sheet_column_map
                WHERE sheet_name = ?
                ORDER BY column_index
                """,
                (SHEET,),
            ).fetchall()
        finally:
            conn.close()

        self.assertEqual(
            [tuple(row) for row in map_rows],
            [
                ("Kategorie", 1, "A", "A1", 1),
                ("Betrag", 2, "B", "B1", 1),
            ],
        )


if __name__ == "__main__":
    unittest.main()
