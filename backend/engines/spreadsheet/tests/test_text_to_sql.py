import sqlite3
import unittest
from unittest.mock import patch

from engines.spreadsheet import query as text_to_sql


class TotalKindLearningHooksTest(unittest.TestCase):
    @staticmethod
    def _build_canonical_fact_conn(rows: list[tuple]) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE workbook_canonical_facts (
                file_path TEXT,
                sheet_name TEXT,
                source_cell_ref TEXT,
                label_text TEXT,
                canonical_label TEXT,
                label_normalized TEXT,
                header_text TEXT,
                period_text TEXT,
                period_grain TEXT,
                period_key TEXT,
                year_hint TEXT,
                quarter_hint TEXT,
                section_title TEXT,
                currency_hint TEXT,
                value_numeric REAL,
                value_text TEXT,
                formula_text TEXT,
                total_kind TEXT,
                is_total INTEGER,
                is_formula INTEGER,
                flagged INTEGER,
                confidence REAL
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO workbook_canonical_facts (
                file_path, sheet_name, source_cell_ref, label_text, canonical_label, label_normalized,
                header_text, period_text, period_grain, period_key, year_hint, quarter_hint, section_title,
                currency_hint, value_numeric, value_text, formula_text, total_kind, is_total, is_formula,
                flagged, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        return conn

    @staticmethod
    def _run_canonical_query(conn: sqlite3.Connection) -> tuple[dict, list[dict]]:
        rendered_rows: list[dict] = []
        fingerprints = [{"file_path": "demo.xlsx", "file_name": "demo.xlsx", "sheet_name": "Sheet1", "raw_headers": "[]"}]

        def fake_render_answer(question: str, rows: list[dict]) -> str:
            rendered_rows.extend(rows)
            return "Rendered"

        with (
            patch.object(text_to_sql, "get_db_connection", return_value=conn),
            patch.object(text_to_sql, "load_schema_fingerprint", return_value=fingerprints),
            patch.object(text_to_sql, "_apply_learning_to_canonical_rows", side_effect=lambda _conn, _file_path, _fps, rows: rows),
            patch.object(text_to_sql, "_render_answer_from_rows", side_effect=fake_render_answer),
            patch.object(text_to_sql, "_record_query_trace_safe"),
            patch.object(text_to_sql, "_promote_query_learning_safe"),
            patch.object(text_to_sql, "log_runtime_event"),
        ):
            result = text_to_sql.query_excel_data(
                "Was ist die Summe?",
                "demo.xlsx",
                sheet_name="Sheet1",
            )
        return result, rendered_rows

    def _assert_total_kinds(self, rows: list[dict], expected: list[str]) -> None:
        self.assertEqual([row["total_kind"] for row in rows], expected)

    def test_explicit_total_suppresses_heuristic_total_in_learning_hooks(self) -> None:
        conn = sqlite3.connect(":memory:")
        rows = [
            {
                "source_cell_ref": "B10",
                "label_text": "Gesamt",
                "total_kind": "explicit_total",
            },
            {
                "source_cell_ref": "B11",
                "label_text": "Ergebnis",
                "total_kind": "heuristic_total",
            },
        ]
        fingerprints = [{"sheet_name": "Sheet1", "raw_headers": "[]"}]

        traced_rows: list[dict] = []
        trace_call: dict = {}
        promoted_call: dict = {}

        def fake_extract_trace_values(filtered_rows: list[dict]) -> tuple[list[str], list[str]]:
            traced_rows.extend(filtered_rows)
            return (
                [row["source_cell_ref"] for row in filtered_rows],
                [row["label_text"] for row in filtered_rows],
            )

        def fake_record_query_trace(*args, **kwargs) -> None:
            trace_call.update(kwargs)

        def fake_promote_successful_fact_rows(*args, **kwargs) -> None:
            promoted_call.update(kwargs)

        with (
            patch.object(text_to_sql, "extract_trace_values", side_effect=fake_extract_trace_values),
            patch.object(text_to_sql, "record_query_trace", side_effect=fake_record_query_trace),
            patch.object(text_to_sql, "promote_successful_fact_rows", side_effect=fake_promote_successful_fact_rows),
        ):
            text_to_sql._record_query_trace_safe(
                conn,
                file_path="demo.xlsx",
                file_name="demo.xlsx",
                question="Was ist die Gesamtsumme?",
                source_mode="canonical_facts",
                selected_sheet="Sheet1",
                result_count=len(rows),
                sql_preview="SELECT * FROM workbook_canonical_facts",
                rows=rows,
            )
            text_to_sql._promote_query_learning_safe(
                conn,
                file_path="demo.xlsx",
                selected_sheet="Sheet1",
                fingerprints=fingerprints,
                rows=rows,
            )

        self._assert_total_kinds(traced_rows, ["explicit_total"])
        self.assertEqual(trace_call["result_count"], 1)
        self.assertEqual(trace_call["matched_cells"], ["B10"])
        self.assertEqual(trace_call["matched_labels"], ["Gesamt"])
        self._assert_total_kinds(promoted_call["rows"], ["explicit_total"])
        conn.close()

    def test_explicit_total_does_not_suppress_subtotal_in_learning_hooks(self) -> None:
        conn = sqlite3.connect(":memory:")
        rows = [
            {
                "source_cell_ref": "B10",
                "label_text": "Gesamt",
                "total_kind": "explicit_total",
            },
            {
                "source_cell_ref": "B12",
                "label_text": "Zwischensumme",
                "total_kind": "subtotal",
            },
        ]
        fingerprints = [{"sheet_name": "Sheet1", "raw_headers": "[]"}]

        traced_rows: list[dict] = []
        trace_call: dict = {}
        promoted_call: dict = {}

        def fake_extract_trace_values(filtered_rows: list[dict]) -> tuple[list[str], list[str]]:
            traced_rows.extend(filtered_rows)
            return (
                [row["source_cell_ref"] for row in filtered_rows],
                [row["label_text"] for row in filtered_rows],
            )

        def fake_record_query_trace(*args, **kwargs) -> None:
            trace_call.update(kwargs)

        def fake_promote_successful_fact_rows(*args, **kwargs) -> None:
            promoted_call.update(kwargs)

        with (
            patch.object(text_to_sql, "extract_trace_values", side_effect=fake_extract_trace_values),
            patch.object(text_to_sql, "record_query_trace", side_effect=fake_record_query_trace),
            patch.object(text_to_sql, "promote_successful_fact_rows", side_effect=fake_promote_successful_fact_rows),
        ):
            text_to_sql._record_query_trace_safe(
                conn,
                file_path="demo.xlsx",
                file_name="demo.xlsx",
                question="Was ist die Gesamtsumme?",
                source_mode="canonical_facts",
                selected_sheet="Sheet1",
                result_count=len(rows),
                sql_preview="SELECT * FROM workbook_canonical_facts",
                rows=rows,
            )
            text_to_sql._promote_query_learning_safe(
                conn,
                file_path="demo.xlsx",
                selected_sheet="Sheet1",
                fingerprints=fingerprints,
                rows=rows,
            )

        self._assert_total_kinds(traced_rows, ["explicit_total", "subtotal"])
        self.assertEqual(trace_call["result_count"], 2)
        self.assertEqual(trace_call["matched_cells"], ["B10", "B12"])
        self.assertEqual(trace_call["matched_labels"], ["Gesamt", "Zwischensumme"])
        self._assert_total_kinds(promoted_call["rows"], ["explicit_total", "subtotal"])
        conn.close()

    def test_explicit_total_does_not_suppress_section_total_in_learning_hooks(self) -> None:
        conn = sqlite3.connect(":memory:")
        rows = [
            {
                "source_cell_ref": "B10",
                "label_text": "Gesamt",
                "total_kind": "explicit_total",
            },
            {
                "source_cell_ref": "B13",
                "label_text": "Gesamt",
                "total_kind": "section_total",
            },
        ]
        fingerprints = [{"sheet_name": "Sheet1", "raw_headers": "[]"}]

        traced_rows: list[dict] = []
        trace_call: dict = {}
        promoted_call: dict = {}

        def fake_extract_trace_values(filtered_rows: list[dict]) -> tuple[list[str], list[str]]:
            traced_rows.extend(filtered_rows)
            return (
                [row["source_cell_ref"] for row in filtered_rows],
                [row["label_text"] for row in filtered_rows],
            )

        def fake_record_query_trace(*args, **kwargs) -> None:
            trace_call.update(kwargs)

        def fake_promote_successful_fact_rows(*args, **kwargs) -> None:
            promoted_call.update(kwargs)

        with (
            patch.object(text_to_sql, "extract_trace_values", side_effect=fake_extract_trace_values),
            patch.object(text_to_sql, "record_query_trace", side_effect=fake_record_query_trace),
            patch.object(text_to_sql, "promote_successful_fact_rows", side_effect=fake_promote_successful_fact_rows),
        ):
            text_to_sql._record_query_trace_safe(
                conn,
                file_path="demo.xlsx",
                file_name="demo.xlsx",
                question="Was ist die Gesamtsumme?",
                source_mode="canonical_facts",
                selected_sheet="Sheet1",
                result_count=len(rows),
                sql_preview="SELECT * FROM workbook_canonical_facts",
                rows=rows,
            )
            text_to_sql._promote_query_learning_safe(
                conn,
                file_path="demo.xlsx",
                selected_sheet="Sheet1",
                fingerprints=fingerprints,
                rows=rows,
            )

        self._assert_total_kinds(traced_rows, ["explicit_total", "section_total"])
        self.assertEqual(trace_call["result_count"], 2)
        self.assertEqual(trace_call["matched_cells"], ["B10", "B13"])
        self.assertEqual(trace_call["matched_labels"], ["Gesamt", "Gesamt"])
        self._assert_total_kinds(promoted_call["rows"], ["explicit_total", "section_total"])
        conn.close()

    def test_explicit_total_suppresses_only_heuristic_total_when_subtotal_is_present(self) -> None:
        conn = sqlite3.connect(":memory:")
        rows = [
            {
                "source_cell_ref": "B10",
                "label_text": "Gesamt",
                "total_kind": "explicit_total",
            },
            {
                "source_cell_ref": "B11",
                "label_text": "Ergebnis",
                "total_kind": "heuristic_total",
            },
            {
                "source_cell_ref": "B12",
                "label_text": "Zwischensumme",
                "total_kind": "subtotal",
            },
        ]
        fingerprints = [{"sheet_name": "Sheet1", "raw_headers": "[]"}]

        traced_rows: list[dict] = []
        trace_call: dict = {}
        promoted_call: dict = {}

        def fake_extract_trace_values(filtered_rows: list[dict]) -> tuple[list[str], list[str]]:
            traced_rows.extend(filtered_rows)
            return (
                [row["source_cell_ref"] for row in filtered_rows],
                [row["label_text"] for row in filtered_rows],
            )

        def fake_record_query_trace(*args, **kwargs) -> None:
            trace_call.update(kwargs)

        def fake_promote_successful_fact_rows(*args, **kwargs) -> None:
            promoted_call.update(kwargs)

        with (
            patch.object(text_to_sql, "extract_trace_values", side_effect=fake_extract_trace_values),
            patch.object(text_to_sql, "record_query_trace", side_effect=fake_record_query_trace),
            patch.object(text_to_sql, "promote_successful_fact_rows", side_effect=fake_promote_successful_fact_rows),
        ):
            text_to_sql._record_query_trace_safe(
                conn,
                file_path="demo.xlsx",
                file_name="demo.xlsx",
                question="Was ist die Gesamtsumme?",
                source_mode="canonical_facts",
                selected_sheet="Sheet1",
                result_count=len(rows),
                sql_preview="SELECT * FROM workbook_canonical_facts",
                rows=rows,
            )
            text_to_sql._promote_query_learning_safe(
                conn,
                file_path="demo.xlsx",
                selected_sheet="Sheet1",
                fingerprints=fingerprints,
                rows=rows,
            )

        self._assert_total_kinds(traced_rows, ["explicit_total", "subtotal"])
        self.assertEqual(trace_call["result_count"], 2)
        self.assertEqual(trace_call["matched_cells"], ["B10", "B12"])
        self.assertEqual(trace_call["matched_labels"], ["Gesamt", "Zwischensumme"])
        self._assert_total_kinds(promoted_call["rows"], ["explicit_total", "subtotal"])
        conn.close()

    def test_explicit_total_suppresses_heuristic_total_before_answer_rendering(self) -> None:
        conn = self._build_canonical_fact_conn(
            [
                ("demo.xlsx", "Sheet1", "B10", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "", "", 100.0, "", "", "explicit_total", 1, 0, 0, 0.7),
                ("demo.xlsx", "Sheet1", "B11", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "", "", 101.0, "", "", "heuristic_total", 1, 0, 0, 0.7),
            ],
        )
        result, rendered_rows = self._run_canonical_query(conn)

        self.assertTrue(result["success"])
        self._assert_total_kinds(result["result_rows"], ["explicit_total"])
        self._assert_total_kinds(rendered_rows, ["explicit_total"])
        conn.close()

    def test_heuristic_total_is_retained_when_no_explicit_total_exists(self) -> None:
        conn = self._build_canonical_fact_conn(
            [
            ("demo.xlsx", "Sheet1", "B11", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "", "", 101.0, "", "", "heuristic_total", 1, 0, 0, 0.7),
            ],
        )
        result, rendered_rows = self._run_canonical_query(conn)

        self.assertTrue(result["success"])
        self._assert_total_kinds(result["result_rows"], ["heuristic_total"])
        self._assert_total_kinds(rendered_rows, ["heuristic_total"])
        conn.close()

    def test_subtotal_is_retained_before_answer_rendering(self) -> None:
        conn = self._build_canonical_fact_conn(
            [
                ("demo.xlsx", "Sheet1", "B12", "Zwischensumme", "zwischensumme", "zwischensumme", "", "", "", "", "", "", "", "", 99.0, "", "", "subtotal", 1, 0, 0, 0.7),
            ],
        )
        result, rendered_rows = self._run_canonical_query(conn)

        self.assertTrue(result["success"])
        self._assert_total_kinds(result["result_rows"], ["subtotal"])
        self._assert_total_kinds(rendered_rows, ["subtotal"])
        conn.close()

    def test_section_total_is_retained_before_answer_rendering(self) -> None:
        conn = self._build_canonical_fact_conn(
            [
                ("demo.xlsx", "Sheet1", "B13", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "", "", 98.0, "", "", "section_total", 1, 0, 0, 0.7),
            ],
        )
        result, rendered_rows = self._run_canonical_query(conn)

        self.assertTrue(result["success"])
        self._assert_total_kinds(result["result_rows"], ["section_total"])
        self._assert_total_kinds(rendered_rows, ["section_total"])
        conn.close()

    def test_explicit_total_suppresses_matching_section_and_heuristic_totals_before_answer_rendering(self) -> None:
        conn = self._build_canonical_fact_conn(
            [
                ("demo.xlsx", "Sheet1", "B10", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "Kosten gesamt", "", 100.0, "", "", "explicit_total", 1, 0, 0, 0.7),
                ("demo.xlsx", "Sheet1", "B11", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "Kosten gesamt", "", 101.0, "", "", "heuristic_total", 1, 0, 0, 0.7),
                ("demo.xlsx", "Sheet1", "B13", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "Kosten gesamt", "", 98.0, "", "", "section_total", 1, 0, 0, 0.7),
            ],
        )
        result, rendered_rows = self._run_canonical_query(conn)

        self.assertTrue(result["success"])
        self._assert_total_kinds(result["result_rows"], ["explicit_total"])
        self._assert_total_kinds(rendered_rows, ["explicit_total"])
        conn.close()

        section_only_conn = self._build_canonical_fact_conn(
            [
                ("demo.xlsx", "Sheet1", "B13", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "Kosten gesamt", "", 98.0, "", "", "section_total", 1, 0, 0, 0.7),
            ],
        )
        section_only_result, section_only_rendered_rows = self._run_canonical_query(section_only_conn)

        self.assertTrue(section_only_result["success"])
        self._assert_total_kinds(section_only_result["result_rows"], ["section_total"])
        self._assert_total_kinds(section_only_rendered_rows, ["section_total"])
        section_only_conn.close()

    def test_explicit_total_ranks_ahead_of_subtotal_before_answer_rendering(self) -> None:
        conn = self._build_canonical_fact_conn(
            [
                ("demo.xlsx", "Sheet1", "B10", "Gesamt", "gesamt", "gesamt", "", "", "", "", "", "", "", "", 100.0, "", "", "explicit_total", 1, 0, 0, 0.7),
                ("demo.xlsx", "Sheet1", "B12", "Zwischensumme", "zwischensumme", "zwischensumme", "", "", "", "", "", "", "", "", 99.0, "", "", "subtotal", 1, 0, 0, 0.7),
            ],
        )
        result, rendered_rows = self._run_canonical_query(conn)

        self.assertTrue(result["success"])
        self._assert_total_kinds(result["result_rows"], ["explicit_total", "subtotal"])
        self._assert_total_kinds(rendered_rows, ["explicit_total", "subtotal"])
        conn.close()


class QuestionDerivedAggregationTest(unittest.TestCase):
    """Deterministic rebuild when the LLM aggregation SQL is shape-rejected.

    Added in the unified port (Task 1.4): benign shape variance in the
    generated SQL must not silently skip the question's sheet and let a
    lower-ranked sheet answer (wrong-sheet fallthrough).
    """

    @staticmethod
    def _build_flat_conn() -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            'CREATE TABLE "sample__Sales" ('
            '"OrderID" REAL, "Region" TEXT, "Revenue" REAL, "Cost" REAL, "Notes" TEXT)'
        )
        conn.executemany(
            'INSERT INTO "sample__Sales" VALUES (?, ?, ?, ?, ?)',
            [
                (1.0, "North", 100.0, 60.0, ""),
                (2.0, "South", 30.0, 20.0, "promo"),
            ],
        )
        return conn

    def test_plain_sum_is_rebuilt(self) -> None:
        conn = self._build_flat_conn()
        sql = text_to_sql._build_question_derived_aggregation_sql(
            conn, "Was ist die Summe der Revenue im Blatt Sales?", "sample__Sales"
        )
        self.assertEqual(
            sql,
            'SELECT SUM("Revenue") AS total_value, 1.0 AS confidence FROM "sample__Sales"',
        )
        conn.close()

    def test_average_maximum_minimum_functions(self) -> None:
        conn = self._build_flat_conn()
        cases = [
            ("Was ist der Durchschnitt der Revenue im Blatt Sales?", "AVG", "average_value"),
            ("Was ist das Maximum der Revenue im Blatt Sales?", "MAX", "maximum_value"),
            ("Was ist das Minimum der Revenue im Blatt Sales?", "MIN", "minimum_value"),
        ]
        for question, func, alias in cases:
            with self.subTest(func=func):
                sql = text_to_sql._build_question_derived_aggregation_sql(
                    conn, question, "sample__Sales"
                )
                self.assertEqual(
                    sql,
                    f'SELECT {func}("Revenue") AS {alias}, 1.0 AS confidence FROM "sample__Sales"',
                )
        conn.close()

    def test_two_named_metric_columns_are_ambiguous(self) -> None:
        conn = self._build_flat_conn()
        self.assertIsNone(
            text_to_sql._build_question_derived_aggregation_sql(
                conn, "Was ist die Summe der Revenue und Cost im Blatt Sales?", "sample__Sales"
            )
        )
        conn.close()

    def test_filter_signals_block_rebuild(self) -> None:
        conn = self._build_flat_conn()
        questions = [
            "Was ist die Summe der Revenue groesser als 2500 im Blatt Sales?",
            "Was ist die Summe der Revenue im Blatt Sales zwischen 2024-01-01 und 2024-03-31?",
            "Was ist die Summe der Revenue im Blatt Sales fuer 2024?",
            "Was ist Summe Revenue minus Summe Cost im Blatt Sales?",
        ]
        for question in questions:
            with self.subTest(question=question):
                self.assertIsNone(
                    text_to_sql._build_question_derived_aggregation_sql(
                        conn, question, "sample__Sales"
                    )
                )
        conn.close()

    def test_without_aggregation_token_or_numeric_column(self) -> None:
        conn = self._build_flat_conn()
        self.assertIsNone(
            text_to_sql._build_question_derived_aggregation_sql(
                conn, "Wie lautet die Revenue im Blatt Sales?", "sample__Sales"
            )
        )
        self.assertIsNone(
            text_to_sql._build_question_derived_aggregation_sql(
                conn, "Was ist die Summe der Region im Blatt Sales?", "sample__Sales"
            )
        )
        conn.close()


class ShapeRejectedLlmSqlFallbackTest(unittest.TestCase):
    """query_excel_data must answer from the ranked sheet via the deterministic
    rebuild when the generated SQL is rejected, and still refuse when the
    question is not rebuildable."""

    HOSTILE_SQL = 'SELECT SUM(s."Revenue") FROM "sample__Sales" s'

    class _FakeLlm:
        def __init__(self, sql: str) -> None:
            self._sql = sql

        def invoke(self, _prompt: str) -> str:
            return self._sql

    def _run(self, question: str) -> dict:
        conn = QuestionDerivedAggregationTest._build_flat_conn()
        conn.execute(
            """
            CREATE TABLE workbook_canonical_facts (
                file_path TEXT, sheet_name TEXT, source_cell_ref TEXT, label_text TEXT,
                canonical_label TEXT, label_normalized TEXT, header_text TEXT, period_text TEXT,
                period_grain TEXT, period_key TEXT, year_hint TEXT, quarter_hint TEXT,
                section_title TEXT, currency_hint TEXT, value_numeric REAL, value_text TEXT,
                formula_text TEXT, total_kind TEXT, is_total INTEGER, is_formula INTEGER,
                flagged INTEGER, confidence REAL
            )
            """
        )
        fingerprints = [{
            "file_path": "sample.xlsx",
            "file_name": "sample.xlsx",
            "sheet_name": "Sales",
            "raw_headers": "[]",
        }]
        with (
            patch.object(text_to_sql, "get_db_connection", return_value=conn),
            patch.object(text_to_sql, "load_schema_fingerprint", return_value=fingerprints),
            patch.object(text_to_sql, "get_schema_context", return_value="ctx"),
            patch.object(text_to_sql, "resolve_table_name", return_value="sample__Sales"),
            patch.object(text_to_sql, "get_sql_llm", return_value=self._FakeLlm(self.HOSTILE_SQL)),
            patch.object(text_to_sql, "_resolve_generated_sql_source_cell_refs", return_value=[]),
            patch.object(text_to_sql, "_record_query_trace_safe"),
            patch.object(text_to_sql, "_promote_query_learning_safe"),
            patch.object(text_to_sql, "log_runtime_event"),
        ):
            result = text_to_sql.query_excel_data(question, "sample.xlsx")
        conn.close()
        return result

    def test_hostile_sql_is_rejected_by_parser(self) -> None:
        self.assertIsNone(text_to_sql._parse_single_aggregation_sql(self.HOSTILE_SQL))

    def test_rebuild_answers_from_ranked_sheet(self) -> None:
        result = self._run("Was ist die Summe der Revenue im Blatt Sales?")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["selected_sheet"], "Sales")
        self.assertEqual(
            result["sql_generated"],
            'SELECT SUM("Revenue") AS total_value, 1.0 AS confidence FROM "sample__Sales"',
        )
        self.assertEqual(result["result_rows"][0]["total_value"], 130.0)

    def test_unrebuildable_question_still_refuses(self) -> None:
        result = self._run("Was ist die Summe der Revenue groesser als 50 im Blatt Sales?")
        self.assertFalse(result["success"])
        self.assertIn("Total-Metadaten", str(result["error"] or ""))


if __name__ == "__main__":
    unittest.main()
