import sqlite3
import sys
import types
import unittest
from unittest import mock


_STUB_TARGETS = (
    "engines.spreadsheet.answerer",
    "engines.spreadsheet.engine_config",
    "engines.spreadsheet.memo_engine",
    "engines.spreadsheet.classifier",
    "engines.spreadsheet.runtime_observability",
    "engines.spreadsheet.query",
)


def _install_stub_modules() -> dict:
    """Stub analyst's siblings so this suite stays hermetic (no model calls).

    Returns the prior sys.modules entries so they can be restored after the
    stubbed import below: unittest discover runs every suite in one process,
    and the other suites must import the real modules.
    """
    saved = {name: sys.modules.get(name) for name in _STUB_TARGETS}

    answerer_module = types.ModuleType("engines.spreadsheet.answerer")
    answerer_module.ask = lambda *args, **kwargs: {}
    sys.modules["engines.spreadsheet.answerer"] = answerer_module

    engine_config_module = types.ModuleType("engines.spreadsheet.engine_config")
    engine_config_module.get_reasoning_model = lambda: "test-model"
    engine_config_module.get_ollama_url = lambda: "http://ollama.invalid"
    engine_config_module.get_num_ctx = lambda: 8192
    sys.modules["engines.spreadsheet.engine_config"] = engine_config_module

    memo_engine_module = types.ModuleType("engines.spreadsheet.memo_engine")
    memo_engine_module.load_all_memos = lambda *args, **kwargs: []
    sys.modules["engines.spreadsheet.memo_engine"] = memo_engine_module

    classifier_module = types.ModuleType("engines.spreadsheet.classifier")
    classifier_module.classify_query = lambda *args, **kwargs: {}
    sys.modules["engines.spreadsheet.classifier"] = classifier_module

    runtime_module = types.ModuleType("engines.spreadsheet.runtime_observability")
    runtime_module.log_runtime_event = lambda *args, **kwargs: None
    sys.modules["engines.spreadsheet.runtime_observability"] = runtime_module

    query_module = types.ModuleType("engines.spreadsheet.query")
    query_module.get_file_index_summary = lambda *args, **kwargs: {}
    query_module.get_question_numeric_entities = lambda *args, **kwargs: []
    query_module.get_sheet_entity_summary = lambda *args, **kwargs: {}
    query_module.format_german_number = lambda value: str(int(value)) if float(value).is_integer() else str(value)
    query_module.get_db_connection = lambda *args, **kwargs: None
    query_module.get_sample_rows = lambda *args, **kwargs: []
    query_module.load_schema_fingerprint = lambda *args, **kwargs: []
    query_module.query_excel_data = lambda *args, **kwargs: {}
    query_module.rank_sheet_candidates = lambda *args, **kwargs: []
    query_module.resolve_table_name = lambda *args, **kwargs: ""
    sys.modules["engines.spreadsheet.query"] = query_module

    return saved


def _restore_modules(saved: dict) -> None:
    """Reinstate prior sys.modules entries; analyst keeps its stub bindings."""
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


_saved_modules = _install_stub_modules()
try:
    import engines.spreadsheet.analyst as analyst_agent
finally:
    _restore_modules(_saved_modules)


class AnalystContextCanonicalFactsTest(unittest.TestCase):
    def test_fact_context_includes_canonical_rows_with_total_kind(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE workbook_canonical_facts (
                file_path TEXT,
                file_name TEXT,
                sheet_name TEXT,
                row_index INTEGER,
                column_index INTEGER,
                source_cell_ref TEXT,
                label_text TEXT,
                header_text TEXT,
                period_text TEXT,
                section_title TEXT,
                value_numeric REAL,
                value_text TEXT,
                total_kind TEXT,
                confidence REAL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO workbook_canonical_facts (
                file_path, file_name, sheet_name, row_index, column_index, source_cell_ref,
                label_text, header_text, period_text, section_title, value_numeric,
                value_text, total_kind, confidence
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "C:/tmp/test.xlsx",
                "test.xlsx",
                "Calc",
                57,
                16,
                "P57",
                "",
                "Euro",
                "",
                "(3) Kombimodell gesamt | Anteil Std-V | Anteil WDL-V",
                132000.0,
                "",
                "section_total",
                0.91,
            ),
        )
        conn.commit()

        with mock.patch.object(analyst_agent, "get_db_connection", return_value=conn), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={
                "file_path": "C:/tmp/test.xlsx",
                "file_name": "test.xlsx",
                "sheet_count": 1,
                "entity_count": 0,
                "company_name": "",
                "fiscal_year": "",
                "period": "",
                "has_validated_figures": False,
            },
        ), mock.patch.object(analyst_agent, "get_question_numeric_entities", return_value=[]):
            context = analyst_agent._build_file_fact_context(
                "C:/tmp/test.xlsx",
                "Was ist der Gesamtwert?",
                [{"sheet_name": "Calc"}],
            )

        self.assertIn("Relevante kanonische Fakten:", context)
        self.assertIn("Calc: Euro = 132000", context)
        self.assertIn("Bereich=(3) Kombimodell gesamt | Anteil Std-V | Anteil WDL-V", context)
        self.assertIn("total_kind=section_total", context)
        self.assertIn("Zelle=P57", context)

    def test_fact_context_suppresses_heuristic_total_when_explicit_total_exists(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE workbook_canonical_facts (
                file_path TEXT,
                file_name TEXT,
                sheet_name TEXT,
                row_index INTEGER,
                column_index INTEGER,
                source_cell_ref TEXT,
                label_text TEXT,
                header_text TEXT,
                period_text TEXT,
                section_title TEXT,
                value_numeric REAL,
                value_text TEXT,
                total_kind TEXT,
                confidence REAL
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO workbook_canonical_facts (
                file_path, file_name, sheet_name, row_index, column_index, source_cell_ref,
                label_text, header_text, period_text, section_title, value_numeric,
                value_text, total_kind, confidence
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "C:/tmp/test.xlsx",
                    "test.xlsx",
                    "Calc",
                    20,
                    6,
                    "F20",
                    "Gesamtkosten",
                    "",
                    "",
                    "Kosten gesamt",
                    29000.0,
                    "",
                    "explicit_total",
                    0.95,
                ),
                (
                    "C:/tmp/test.xlsx",
                    "test.xlsx",
                    "Calc",
                    21,
                    6,
                    "F21",
                    "",
                    "",
                    "",
                    "Kosten gesamt",
                    29000.0,
                    "",
                    "heuristic_total",
                    0.94,
                ),
            ],
        )
        conn.commit()

        with mock.patch.object(analyst_agent, "get_db_connection", return_value=conn), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={
                "file_path": "C:/tmp/test.xlsx",
                "file_name": "test.xlsx",
                "sheet_count": 1,
                "entity_count": 0,
                "company_name": "",
                "fiscal_year": "",
                "period": "",
                "has_validated_figures": False,
            },
        ), mock.patch.object(analyst_agent, "get_question_numeric_entities", return_value=[]):
            context = analyst_agent._build_file_fact_context(
                "C:/tmp/test.xlsx",
                "Was ist die Summe der Kosten?",
                [{"sheet_name": "Calc"}],
            )

        self.assertIn("total_kind=explicit_total", context)
        self.assertIn("Zelle=F20", context)
        self.assertNotIn("total_kind=heuristic_total", context)
        self.assertNotIn("Zelle=F21", context)

    def test_fact_context_keeps_section_total_while_suppressing_heuristic_total(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute(
            """
            CREATE TABLE workbook_canonical_facts (
                file_path TEXT,
                file_name TEXT,
                sheet_name TEXT,
                row_index INTEGER,
                column_index INTEGER,
                source_cell_ref TEXT,
                label_text TEXT,
                header_text TEXT,
                period_text TEXT,
                section_title TEXT,
                value_numeric REAL,
                value_text TEXT,
                total_kind TEXT,
                confidence REAL
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO workbook_canonical_facts (
                file_path, file_name, sheet_name, row_index, column_index, source_cell_ref,
                label_text, header_text, period_text, section_title, value_numeric,
                value_text, total_kind, confidence
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "C:/tmp/test.xlsx",
                    "test.xlsx",
                    "Calc",
                    20,
                    6,
                    "F20",
                    "Gesamtkosten",
                    "",
                    "",
                    "Kosten gesamt",
                    29000.0,
                    "",
                    "explicit_total",
                    0.95,
                ),
                (
                    "C:/tmp/test.xlsx",
                    "test.xlsx",
                    "Calc",
                    21,
                    6,
                    "F21",
                    "",
                    "",
                    "",
                    "Kosten gesamt",
                    29000.0,
                    "",
                    "heuristic_total",
                    0.94,
                ),
                (
                    "C:/tmp/test.xlsx",
                    "test.xlsx",
                    "Calc",
                    22,
                    16,
                    "P57",
                    "",
                    "Euro",
                    "",
                    "(3) Kombimodell gesamt | Anteil Std-V | Anteil WDL-V",
                    132000.0,
                    "",
                    "section_total",
                    0.93,
                ),
            ],
        )
        conn.commit()

        with mock.patch.object(analyst_agent, "get_db_connection", return_value=conn), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={
                "file_path": "C:/tmp/test.xlsx",
                "file_name": "test.xlsx",
                "sheet_count": 1,
                "entity_count": 0,
                "company_name": "",
                "fiscal_year": "",
                "period": "",
                "has_validated_figures": False,
            },
        ), mock.patch.object(analyst_agent, "get_question_numeric_entities", return_value=[]):
            context = analyst_agent._build_file_fact_context(
                "C:/tmp/test.xlsx",
                "Was ist die Summe der Kosten?",
                [{"sheet_name": "Calc"}],
            )

        self.assertIn("total_kind=explicit_total", context)
        self.assertIn("Zelle=F20", context)
        self.assertIn("total_kind=section_total", context)
        self.assertIn("Zelle=P57", context)
        self.assertNotIn("total_kind=heuristic_total", context)
        self.assertNotIn("Zelle=F21", context)

    def test_deep_reason_route_promotes_sql_fact_provenance_to_result_payload(self) -> None:
        def fake_deep_reason(*args, **kwargs):
            return "Antwort"

        fake_deep_reason.last_fallback_used = False

        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "EXPLAIN_FIGURE"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.91,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            return_value="Sheet context",
        ), mock.patch.object(
            analyst_agent,
            "_deep_reason_over_context",
            new=fake_deep_reason,
        ):
            result = analyst_agent.ask(
                "Woher kommt der Betrag?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "Analyst: EXPLAIN_FIGURE (test-model)")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.91)

    def test_explain_figure_fallback_stays_bounded_and_provenance_backed(self) -> None:
        def fake_deep_reason(*args, **kwargs):
            return "Bitte formulieren Sie die Frage etwas konkreter."

        fake_deep_reason.last_fallback_used = True
        conn = mock.Mock()

        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "EXPLAIN_FIGURE"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[
                {
                    "sheet_name": "Calc",
                    "sheet_type": "calculation",
                    "row_count": 80,
                    "col_count": 16,
                    "headers": ["Artikel", "Menge", "Kosten"],
                },
                {
                    "sheet_name": "Input",
                    "sheet_type": "data",
                    "row_count": 25,
                    "col_count": 6,
                    "headers": ["Artikel", "Preis"],
                },
            ],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "label_text": "Gesamtwert",
                        "confidence": 0.91,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            side_effect=lambda record: f"Sheet context {record['sheet_name']}",
        ), mock.patch.object(
            analyst_agent,
            "_deep_reason_over_context",
            new=fake_deep_reason,
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=conn,
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/test.xlsx", "file_name": "test.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[
                {
                    "sheet_name": "Calc",
                    "source_cell_ref": "P57",
                    "label_text": "Gesamtwert",
                    "value_numeric": 132000.0,
                    "confidence": 0.91,
                },
                {
                    "sheet_name": "Input",
                    "source_cell_ref": "B12",
                    "label_text": "Einzelpreis",
                    "value_numeric": 2.9,
                    "confidence": 0.82,
                },
            ],
        ):
            result = analyst_agent.ask(
                "Woher kommt der Gesamtwert?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "Analyst: EXPLAIN_FIGURE (test-model)")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.91)
        self.assertIn("Blatt Calc", result["answer"])
        self.assertIn("Zelle P57", result["answer"])
        self.assertIn("132000", result["answer"])
        self.assertIn("Konsultierte Blaetter: Calc, Input.", result["answer"])
        self.assertIn("Belegte Fakten:", result["answer"])
        self.assertIn("Input B12", result["answer"])
        self.assertNotIn("Bitte formulieren Sie die Frage etwas konkreter", result["answer"])
        self.assertLessEqual(len(result["answer"].splitlines()), 4)

    def test_workbook_overview_route_promotes_fact_provenance_to_result_payload(self) -> None:
        conn = mock.Mock()

        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "WORKBOOK_OVERVIEW"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_inventory_text",
            return_value="Inventory",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            return_value="Sheet context",
        ), mock.patch.object(
            analyst_agent,
            "_reason_over_context",
            return_value="Antwort",
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=conn,
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/test.xlsx", "file_name": "test.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[
                {
                    "sheet_name": "Calc",
                    "source_cell_ref": "P57",
                    "confidence": 0.88,
                    "value_numeric": 132000.0,
                }
            ],
        ):
            result = analyst_agent.ask(
                "Gib mir einen Ueberblick",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "WORKBOOK_OVERVIEW")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.88)

    def test_workbook_overview_fallback_stays_bounded_and_provenance_aligned(self) -> None:
        conn = mock.Mock()
        records = [
            {
                "sheet_name": "README",
                "sheet_type": "reference",
                "row_count": 8,
                "col_count": 2,
                "headers": ["Hinweis"],
            },
            {
                "sheet_name": "Summary_Mixed",
                "sheet_type": "summary",
                "row_count": 42,
                "col_count": 6,
                "headers": ["Status", "Kategorie", "Betrag"],
                "memo": {"narrative": "Gemischtes Uebersichtsblatt fuer die Fallzusammenfassung."},
            },
            {
                "sheet_name": "Kontenabgleich",
                "sheet_type": "data",
                "row_count": 71,
                "col_count": 9,
                "headers": ["Konto", "Delta", "Kommentar"],
                "memo": {"narrative": "Kontenabgleich mit markierten Abweichungen."},
            },
            {
                "sheet_name": "Belege_OCR",
                "sheet_type": "reference",
                "row_count": 65,
                "col_count": 4,
                "headers": ["Beleg", "OCR", "Betrag"],
                "memo": {"narrative": "OCR-Extrakte der Belege fuer den Abgleich."},
            },
            {
                "sheet_name": "ESt_2024_messy",
                "sheet_type": "calculation",
                "row_count": 90,
                "col_count": 12,
                "headers": ["Feld", "Wert"],
            },
        ]

        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "WORKBOOK_OVERVIEW"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=records,
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={
                "plan_summary": "Plan",
                "relevant_sheets": ["Summary_Mixed", "Kontenabgleich", "Belege_OCR"],
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_inventory_text",
            return_value="Inventory",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            side_effect=lambda record: f"Sheet context {record['sheet_name']}",
        ), mock.patch.object(
            analyst_agent,
            "_reason_over_context",
            side_effect=RuntimeError("timeout"),
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=conn,
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/messy.xlsx", "file_name": "messy.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[
                {
                    "sheet_name": "Summary_Mixed",
                    "source_cell_ref": "D5",
                    "label_text": "Versicherung",
                    "value_numeric": 5865.0,
                    "confidence": 0.84,
                },
                {
                    "sheet_name": "Kontenabgleich",
                    "source_cell_ref": "I18",
                    "label_text": "Kapitalertrag",
                    "value_numeric": 47000.0,
                    "confidence": 0.77,
                },
            ],
        ):
            result = analyst_agent.ask(
                "Gib mir einen Ueberblick ueber die Datei",
                "C:/tmp/messy.xlsx",
            )

        self.assertEqual(result["route_used"], "WORKBOOK_OVERVIEW")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/messy.xlsx")
        self.assertEqual(result["source_sheets"], ["Summary_Mixed", "Kontenabgleich"])
        self.assertEqual(result["source_cell_refs"], ["D5", "I18"])
        self.assertEqual(result["confidence"], 0.77)
        self.assertIn("Die Datei enthaelt insgesamt 5 Blaetter.", result["answer"])
        self.assertIn("Summary_Mixed", result["answer"])
        self.assertIn("Kontenabgleich", result["answer"])
        self.assertIn("Belege_OCR", result["answer"])
        self.assertNotIn("README", result["answer"])
        self.assertIn("Belegte Fakten:", result["answer"])
        self.assertIn("Summary_Mixed D5", result["answer"])
        self.assertIn("Kontenabgleich I18", result["answer"])
        self.assertLessEqual(len(result["answer"].splitlines()), 5)

    def test_workbook_overview_reasoning_context_uses_only_planned_sheets(self) -> None:
        conn = mock.Mock()
        records = [
            {"sheet_name": "README", "sheet_type": "reference", "row_count": 8, "col_count": 2, "headers": ["Hinweis"]},
            {"sheet_name": "Summary_Mixed", "sheet_type": "summary", "row_count": 42, "col_count": 6, "headers": ["Status"]},
            {"sheet_name": "Kontenabgleich", "sheet_type": "data", "row_count": 71, "col_count": 9, "headers": ["Konto"]},
            {"sheet_name": "Belege_OCR", "sheet_type": "reference", "row_count": 65, "col_count": 4, "headers": ["Beleg"]},
        ]
        captured_context = {"text": ""}

        def fake_reason(_question: str, _route: str, context_text: str) -> str:
            captured_context["text"] = context_text
            return "Antwort"

        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "WORKBOOK_OVERVIEW"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=records,
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Summary_Mixed", "Kontenabgleich"]},
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_inventory_text",
            return_value="Inventory",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            side_effect=lambda record: f"Sheet context {record['sheet_name']}",
        ), mock.patch.object(
            analyst_agent,
            "_reason_over_context",
            side_effect=fake_reason,
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=conn,
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/messy.xlsx", "file_name": "messy.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[],
        ):
            result = analyst_agent.ask(
                "Gib mir einen Ueberblick ueber die Datei",
                "C:/tmp/messy.xlsx",
            )

        self.assertEqual(result["route_used"], "WORKBOOK_OVERVIEW")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_sheets"], ["Summary_Mixed", "Kontenabgleich"])
        self.assertIn("Sheet context Summary_Mixed", captured_context["text"])
        self.assertIn("Sheet context Kontenabgleich", captured_context["text"])
        self.assertNotIn("Sheet context README", captured_context["text"])
        self.assertNotIn("Sheet context Belege_OCR", captured_context["text"])

    def test_sql_legacy_fallback_promotes_available_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": False,
                "result_count": 0,
                "result_rows": [],
                "attempted_sheets": ["Calc"],
                "selected_sheet": "",
            },
        ), mock.patch.object(
            analyst_agent,
            "_heuristic_numeric_lookup",
            return_value=(None, []),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_LOOKUP -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_deep_reason_early_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "EXPLAIN_FIGURE"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": []},
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Woher kommt der Betrag?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "EXPLAIN_FIGURE -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_period_comparison_early_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "PERIOD_COMPARISON"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Vergleiche die Perioden",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "PERIOD_COMPARISON -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_discrepancy_early_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "DISCREPANCY"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Wo ist die Abweichung?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "DISCREPANCY -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_workbook_overview_early_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "WORKBOOK_OVERVIEW"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Gib mir eine Uebersicht",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "WORKBOOK_OVERVIEW -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_sheet_navigation_early_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SHEET_NAVIGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Welches Blatt brauche ich?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SHEET_NAVIGATION -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_rag_synthesis_early_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "RAG_SYNTHESIS"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Was steht im Dokument?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "RAG_SYNTHESIS -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_workbook_overview_no_records_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "WORKBOOK_OVERVIEW"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Gib mir eine Uebersicht",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "WORKBOOK_OVERVIEW -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_sheet_navigation_no_records_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SHEET_NAVIGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Welches Blatt brauche ich?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SHEET_NAVIGATION -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_rag_synthesis_no_records_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "RAG_SYNTHESIS"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Was steht im Dokument?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "RAG_SYNTHESIS -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_period_comparison_no_records_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "PERIOD_COMPARISON"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Vergleiche die Perioden",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "PERIOD_COMPARISON -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_discrepancy_no_records_legacy_fallback_promotes_planning_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "DISCREPANCY"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={"answer": "Legacy-Antwort", "route_used": "Legacy"},
        ):
            result = analyst_agent.ask(
                "Wo ist die Abweichung?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "DISCREPANCY -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result.get("source_cell_refs"), [])
        self.assertIsNone(result.get("confidence"))

    def test_explain_figure_ambiguity_gate_preserves_provenance_and_skips_clean_answer(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "EXPLAIN_FIGURE"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}, {"sheet_name": "Input"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.41,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc", "Input"],
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            side_effect=lambda record: f"Sheet context {record['sheet_name']}",
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=mock.Mock(),
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/test.xlsx", "file_name": "test.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ), mock.patch.object(
            analyst_agent,
            "_deep_reason_over_context",
            side_effect=AssertionError("deep reasoning should not run after ambiguity gate"),
        ):
            result = analyst_agent.ask(
                "Woher kommt der Betrag?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung – Bitte im Workbook prüfen"
        self.assertEqual(result["route_used"], "EXPLAIN_FIGURE")
        self.assertFalse(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)
        self.assertEqual(result["sheets_consulted"], ["Calc", "Input"])
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook prüfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )

    def test_discrepancy_ambiguity_gate_preserves_provenance_and_skips_clean_answer(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "DISCREPANCY"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}, {"sheet_name": "Input"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.41,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc", "Input"],
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            side_effect=lambda record: f"Sheet context {record['sheet_name']}",
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=mock.Mock(),
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/test.xlsx", "file_name": "test.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ), mock.patch.object(
            analyst_agent,
            "_deep_reason_over_context",
            side_effect=AssertionError("deep reasoning should not run after ambiguity gate"),
        ):
            result = analyst_agent.ask(
                "Warum stimmen die Werte nicht ueberein?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung – Bitte im Workbook prüfen"
        self.assertEqual(result["route_used"], "DISCREPANCY")
        self.assertFalse(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)
        self.assertEqual(result["sheets_consulted"], ["Calc", "Input"])
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook prüfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )

    def test_period_comparison_ambiguity_gate_preserves_provenance_and_skips_clean_answer(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "PERIOD_COMPARISON"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}, {"sheet_name": "Input"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.41,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc", "Input"],
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            side_effect=lambda record: f"Sheet context {record['sheet_name']}",
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=mock.Mock(),
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/test.xlsx", "file_name": "test.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ), mock.patch.object(
            analyst_agent,
            "_deep_reason_over_context",
            side_effect=AssertionError("deep reasoning should not run after ambiguity gate"),
        ):
            result = analyst_agent.ask(
                "Wie unterscheidet sich der Wert zwischen den Perioden?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung – Bitte im Workbook prüfen"
        self.assertEqual(result["route_used"], "PERIOD_COMPARISON")
        self.assertFalse(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)
        self.assertEqual(result["sheets_consulted"], ["Calc", "Input"])
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook prüfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )

    def test_period_comparison_reasoning_fallback_sets_warning_and_keeps_provenance(self) -> None:
        def fake_deep_reason(*args, **kwargs):
            return "Unsichere Antwort"

        fake_deep_reason.last_fallback_used = True
        fake_deep_reason.last_model_used = "test-model"

        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "PERIOD_COMPARISON"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}, {"sheet_name": "Input"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.81,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc", "Input"],
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_file_fact_context",
            return_value="Fact context",
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            side_effect=lambda record: f"Sheet context {record['sheet_name']}",
        ), mock.patch.object(
            analyst_agent,
            "get_db_connection",
            return_value=mock.Mock(),
        ), mock.patch.object(
            analyst_agent,
            "get_file_index_summary",
            return_value={"file_path": "C:/tmp/test.xlsx", "file_name": "test.xlsx"},
        ), mock.patch.object(
            analyst_agent,
            "_load_canonical_fact_rows",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=None,
        ), mock.patch.object(
            analyst_agent,
            "_deep_reason_over_context",
            new=fake_deep_reason,
        ):
            result = analyst_agent.ask(
                "Wie unterscheiden sich die Werte zwischen den Perioden?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "Analyst: PERIOD_COMPARISON (test-model)")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], "Unsichere Antwort")
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.81)
        self.assertEqual(result["sheets_consulted"], ["Calc", "Input"])

    def test_sheet_navigation_keeps_planned_sheet_provenance_without_cell_claims(self) -> None:
        records = [
            {"sheet_name": "README", "sheet_type": "reference"},
            {"sheet_name": "Summary_Mixed", "sheet_type": "summary"},
            {"sheet_name": "Kontenabgleich", "sheet_type": "data"},
        ]

        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SHEET_NAVIGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=records,
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Summary_Mixed"]},
        ), mock.patch.object(
            analyst_agent,
            "_answer_sheet_navigation",
            return_value="Navigations-Antwort",
        ):
            result = analyst_agent.ask(
                "Welches Blatt ist fuer die Uebersicht relevant?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SHEET_NAVIGATION")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["answer"], "Navigations-Antwort")
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Summary_Mixed"])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertEqual(result["sheets_consulted"], ["Summary_Mixed"])
        self.assertIsNone(result["confidence"])

    def test_formula_explanation_legacy_path_promotes_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "FORMULA_EXPLANATION"},
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "Legacy-Antwort",
                "route_used": "FormulaLegacy",
                "sheets_consulted": ["Calc"],
                "source_cell": "P57",
                "confidence": 0.84,
            },
        ):
            result = analyst_agent.ask(
                "Erklaere die Formel",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "FORMULA_EXPLANATION -> FormulaLegacy")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.84)

    def test_inventory_failure_legacy_fallback_promotes_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "Legacy-Antwort",
                "route_used": "Legacy",
                "source_cell": "P57",
                "confidence": 0.73,
            },
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_LOOKUP -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.73)

    def test_inventory_failure_legacy_fallback_reapplies_ambiguity_gate_for_nested_sql_result(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "132000",
                "route_used": "Legacy",
                "sql_result": {
                    "success": True,
                    "result_count": 1,
                    "result_rows": [
                        {
                            "sheet_name": "Calc",
                            "source_cell_ref": "P57",
                            "confidence": 0.41,
                            "value_numeric": 132000.0,
                        }
                    ],
                    "selected_sheet": "Calc",
                },
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung \u2013 Bitte im Workbook pr\u00fcfen"
        self.assertEqual(result["route_used"], "SQL_LOOKUP -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook pr\u00fcfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)

    def test_no_records_legacy_fallback_promotes_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "Legacy-Antwort",
                "route_used": "Legacy",
                "source_cell": "P57",
                "confidence": 0.69,
            },
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_LOOKUP -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.69)

    def test_no_records_legacy_fallback_reapplies_ambiguity_gate_for_nested_sql_result(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "132000",
                "route_used": "Legacy",
                "sql_result": {
                    "success": True,
                    "result_count": 1,
                    "result_rows": [
                        {
                            "sheet_name": "Calc",
                            "source_cell_ref": "P57",
                            "confidence": 0.41,
                            "value_numeric": 132000.0,
                        }
                    ],
                    "selected_sheet": "Calc",
                },
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung \u2013 Bitte im Workbook pr\u00fcfen"
        self.assertEqual(result["route_used"], "SQL_LOOKUP -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook pr\u00fcfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)

    def test_successful_sql_lookup_promotes_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.82,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc"],
                "answer_german": "132000",
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=None,
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_LOOKUP")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.82)

    def test_sql_lookup_ambiguity_gate_preserves_provenance_and_skips_clean_answer(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.41,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc"],
                "answer_german": "132000",
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung \u2013 Bitte im Workbook pr\u00fcfen"
        self.assertEqual(result["route_used"], "SQL_LOOKUP")
        self.assertFalse(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook pr\u00fcfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)

    def test_sql_aggregation_ambiguity_gate_preserves_provenance_and_skips_clean_answer(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_AGGREGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.41,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc"],
                "answer_german": "132000",
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ):
            result = analyst_agent.ask(
                "Wie hoch ist die Summe?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung \u2013 Bitte im Workbook pr\u00fcfen"
        self.assertEqual(result["route_used"], "SQL_AGGREGATION")
        self.assertFalse(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook pr\u00fcfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)

    def test_sql_aggregation_legacy_fallback_reapplies_ambiguity_gate_for_nested_sql_result(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_AGGREGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "132000",
                "route_used": "Legacy",
                "sql_result": {
                    "success": True,
                    "result_count": 1,
                    "result_rows": [
                        {
                            "sheet_name": "Calc",
                            "source_cell_ref": "P57",
                            "confidence": 0.41,
                            "value_numeric": 132000.0,
                        }
                    ],
                    "selected_sheet": "Calc",
                },
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ):
            result = analyst_agent.ask(
                "Wie hoch ist die Summe?",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung \u2013 Bitte im Workbook pr\u00fcfen"
        self.assertEqual(result["route_used"], "SQL_AGGREGATION -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook pr\u00fcfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)

    def test_sql_aggregation_inventory_failure_legacy_fallback_promotes_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_AGGREGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "Legacy-Antwort",
                "route_used": "Legacy",
                "source_cell": "P57",
                "confidence": 0.73,
            },
        ):
            result = analyst_agent.ask(
                "Wie hoch ist die Summe?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_AGGREGATION -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.73)

    def test_sql_aggregation_no_records_legacy_fallback_promotes_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_AGGREGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "Legacy-Antwort",
                "route_used": "Legacy",
                "source_cell": "P57",
                "confidence": 0.69,
            },
        ):
            result = analyst_agent.ask(
                "Wie hoch ist die Summe?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_AGGREGATION -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.69)

    def test_successful_sql_synthesis_path_promotes_top_level_provenance(self) -> None:
        custom_sql_routes = set(analyst_agent.SQL_LIKE_ROUTES)
        custom_sql_routes.add("CUSTOM_SQL_SYNTH")

        with mock.patch.object(
            analyst_agent,
            "SQL_LIKE_ROUTES",
            custom_sql_routes,
        ), mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "CUSTOM_SQL_SYNTH"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.81,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc"],
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            return_value="Sheet context",
        ), mock.patch.object(
            analyst_agent,
            "_reason_over_context",
            return_value="Synth-Antwort",
        ):
            result = analyst_agent.ask(
                "Analysiere die Kennzahl",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "CUSTOM_SQL_SYNTH")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.81)

    def test_sql_synthesis_ambiguity_gate_preserves_provenance_and_skips_clean_answer(self) -> None:
        custom_sql_routes = set(analyst_agent.SQL_LIKE_ROUTES)
        custom_sql_routes.add("CUSTOM_SQL_SYNTH")

        with mock.patch.object(
            analyst_agent,
            "SQL_LIKE_ROUTES",
            custom_sql_routes,
        ), mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "CUSTOM_SQL_SYNTH"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.41,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc"],
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ), mock.patch.object(
            analyst_agent,
            "_reason_over_context",
            side_effect=AssertionError("synthesis should not run after ambiguity gate"),
        ):
            result = analyst_agent.ask(
                "Analysiere die Kennzahl",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung \u2013 Bitte im Workbook pr\u00fcfen"
        self.assertEqual(result["route_used"], "CUSTOM_SQL_SYNTH")
        self.assertFalse(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook pr\u00fcfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)

    def test_sql_synthesis_inventory_failure_legacy_fallback_reapplies_ambiguity_gate_for_nested_sql_result(self) -> None:
        custom_sql_routes = set(analyst_agent.SQL_LIKE_ROUTES)
        custom_sql_routes.add("CUSTOM_SQL_SYNTH")

        with mock.patch.object(
            analyst_agent,
            "SQL_LIKE_ROUTES",
            custom_sql_routes,
        ), mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "CUSTOM_SQL_SYNTH"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "132000",
                "route_used": "Legacy",
                "sql_result": {
                    "success": True,
                    "result_count": 1,
                    "result_rows": [
                        {
                            "sheet_name": "Calc",
                            "source_cell_ref": "P57",
                            "confidence": 0.41,
                            "value_numeric": 132000.0,
                        }
                    ],
                    "selected_sheet": "Calc",
                },
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_ambiguity_response",
            return_value=analyst_agent.AmbiguityResponse(
                value_found=132000.0,
                source_cell="P57",
                confidence=0.41,
            ),
        ):
            result = analyst_agent.ask(
                "Analysiere die Kennzahl",
                "C:/tmp/test.xlsx",
            )

        expected_message = "Unsichere Zuordnung \u2013 Bitte im Workbook pr\u00fcfen"
        self.assertEqual(result["route_used"], "CUSTOM_SQL_SYNTH -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], expected_message)
        self.assertEqual(
            result["ambiguity_response"],
            {
                "message": expected_message,
                "value_found": 132000.0,
                "source_cell": "P57",
                "confidence": 0.41,
                "reason": "Unsichere Zuordnung",
                "action": "Bitte im Workbook pr\u00fcfen",
                "value": 132000.0,
                "source_cell_refs": ["P57"],
                "flag_reason": None,
            },
        )
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.41)

    def test_sql_synthesis_inventory_failure_legacy_fallback_promotes_top_level_provenance(self) -> None:
        custom_sql_routes = set(analyst_agent.SQL_LIKE_ROUTES)
        custom_sql_routes.add("CUSTOM_SQL_SYNTH")

        with mock.patch.object(
            analyst_agent,
            "SQL_LIKE_ROUTES",
            custom_sql_routes,
        ), mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "CUSTOM_SQL_SYNTH"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "Legacy-Antwort",
                "route_used": "Legacy",
                "source_cell": "P57",
                "confidence": 0.73,
            },
        ):
            result = analyst_agent.ask(
                "Analysiere die Kennzahl",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "CUSTOM_SQL_SYNTH -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.73)

    def test_sql_synthesis_no_records_legacy_fallback_promotes_top_level_provenance(self) -> None:
        custom_sql_routes = set(analyst_agent.SQL_LIKE_ROUTES)
        custom_sql_routes.add("CUSTOM_SQL_SYNTH")

        with mock.patch.object(
            analyst_agent,
            "SQL_LIKE_ROUTES",
            custom_sql_routes,
        ), mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "CUSTOM_SQL_SYNTH"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[],
        ), mock.patch.object(
            analyst_agent,
            "legacy_ask",
            return_value={
                "answer": "Legacy-Antwort",
                "route_used": "Legacy",
                "source_cell": "P57",
                "confidence": 0.69,
            },
        ):
            result = analyst_agent.ask(
                "Analysiere die Kennzahl",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "CUSTOM_SQL_SYNTH -> Legacy")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.69)

    def test_sql_synthesis_fallback_flips_warning_state_and_keeps_provenance(self) -> None:
        custom_sql_routes = set(analyst_agent.SQL_LIKE_ROUTES)
        custom_sql_routes.add("CUSTOM_SQL_SYNTH")

        with mock.patch.object(
            analyst_agent,
            "SQL_LIKE_ROUTES",
            custom_sql_routes,
        ), mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "CUSTOM_SQL_SYNTH"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": True,
                "result_count": 1,
                "result_rows": [
                    {
                        "sheet_name": "Calc",
                        "source_cell_ref": "P57",
                        "confidence": 0.8,
                        "value_numeric": 132000.0,
                    }
                ],
                "selected_sheet": "Calc",
                "attempted_sheets": ["Calc"],
                "answer_german": "SQL-Antwort",
            },
        ), mock.patch.object(
            analyst_agent,
            "_build_sheet_context",
            return_value="Sheet context",
        ), mock.patch.object(
            analyst_agent,
            "_reason_over_context",
            side_effect=RuntimeError("boom"),
        ):
            result = analyst_agent.ask(
                "Analysiere die Kennzahl",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "CUSTOM_SQL_SYNTH")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], "SQL-Antwort")
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc"])
        self.assertEqual(result["source_cell_refs"], ["P57"])
        self.assertEqual(result["confidence"], 0.8)

    def test_sql_evidence_scan_fallback_flips_warning_state_and_keeps_planned_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_LOOKUP"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}, {"sheet_name": "Input"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": False,
                "result_count": 0,
                "result_rows": [],
                "attempted_sheets": ["Calc", "Input"],
                "selected_sheet": "",
            },
        ), mock.patch.object(
            analyst_agent,
            "_heuristic_numeric_lookup",
            return_value=("Heuristische Antwort", ["Calc"]),
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_LOOKUP -> EVIDENCE_SCAN")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], "Heuristische Antwort")
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc", "Input"])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertEqual(result["sheets_consulted"], ["Calc"])
        self.assertIsNone(result["confidence"])

    def test_sql_aggregation_evidence_scan_fallback_flips_warning_state_and_keeps_planned_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "SQL_AGGREGATION"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}, {"sheet_name": "Input"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": False,
                "result_count": 0,
                "result_rows": [],
                "attempted_sheets": ["Calc", "Input"],
                "selected_sheet": "",
            },
        ), mock.patch.object(
            analyst_agent,
            "_heuristic_numeric_lookup",
            return_value=("Heuristische Summen-Antwort", ["Calc"]),
        ):
            result = analyst_agent.ask(
                "Wie hoch ist die Summe?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_AGGREGATION -> EVIDENCE_SCAN")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], "Heuristische Summen-Antwort")
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc", "Input"])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertEqual(result["sheets_consulted"], ["Calc"])
        self.assertIsNone(result["confidence"])

    def test_sql_synthesis_evidence_scan_fallback_flips_warning_state_and_keeps_planned_provenance(self) -> None:
        custom_sql_routes = set(analyst_agent.SQL_LIKE_ROUTES)
        custom_sql_routes.add("CUSTOM_SQL_SYNTH")

        with mock.patch.object(
            analyst_agent,
            "SQL_LIKE_ROUTES",
            custom_sql_routes,
        ), mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={"route": "CUSTOM_SQL_SYNTH"},
        ), mock.patch.object(
            analyst_agent,
            "_load_inventory",
            return_value=[{"sheet_name": "Calc"}, {"sheet_name": "Input"}],
        ), mock.patch.object(
            analyst_agent,
            "_plan",
            return_value={"plan_summary": "Plan", "relevant_sheets": ["Calc", "Input"]},
        ), mock.patch.object(
            analyst_agent,
            "query_excel_data",
            return_value={
                "success": False,
                "result_count": 0,
                "result_rows": [],
                "attempted_sheets": ["Calc", "Input"],
                "selected_sheet": "",
            },
        ), mock.patch.object(
            analyst_agent,
            "_heuristic_numeric_lookup",
            return_value=("Heuristische Synthese-Antwort", ["Calc"]),
        ):
            result = analyst_agent.ask(
                "Analysiere die Kennzahl",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "CUSTOM_SQL_SYNTH -> EVIDENCE_SCAN")
        self.assertTrue(result["fallback_used"])
        self.assertTrue(result["warning_state"])
        self.assertEqual(result["answer"], "Heuristische Synthese-Antwort")
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], ["Calc", "Input"])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertEqual(result["sheets_consulted"], ["Calc"])
        self.assertIsNone(result["confidence"])

    def test_clarification_path_populates_normalized_top_level_provenance(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "SQL_LOOKUP",
                "clarification_needed": True,
                "clarification_question": "Welche Periode meinen Sie?",
            },
        ):
            result = analyst_agent.ask(
                "Was ist der Wert?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SQL_LOOKUP")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_explain_figure_clarification_stays_non_warning_without_provenance_claims(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "EXPLAIN_FIGURE",
                "clarification_needed": True,
                "clarification_question": "Welche Kennzahl meinen Sie genau?",
            },
        ):
            result = analyst_agent.ask(
                "Woher kommt der Betrag?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "EXPLAIN_FIGURE")
        self.assertTrue(result["clarification_needed"])
        self.assertEqual(result["clarification_question"], "Welche Kennzahl meinen Sie genau?")
        self.assertEqual(result["answer"], "Welche Kennzahl meinen Sie genau?")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_period_comparison_clarification_stays_non_warning_without_provenance_claims(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "PERIOD_COMPARISON",
                "clarification_needed": True,
                "clarification_question": "Welche beiden Perioden sollen verglichen werden?",
            },
        ):
            result = analyst_agent.ask(
                "Wie unterscheiden sich die Perioden?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "PERIOD_COMPARISON")
        self.assertTrue(result["clarification_needed"])
        self.assertEqual(result["clarification_question"], "Welche beiden Perioden sollen verglichen werden?")
        self.assertEqual(result["answer"], "Welche beiden Perioden sollen verglichen werden?")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_discrepancy_clarification_stays_non_warning_without_provenance_claims(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "DISCREPANCY",
                "clarification_needed": True,
                "clarification_question": "Welche beiden Werte oder Bereiche sollen verglichen werden?",
            },
        ):
            result = analyst_agent.ask(
                "Wo ist die Abweichung?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "DISCREPANCY")
        self.assertTrue(result["clarification_needed"])
        self.assertEqual(
            result["clarification_question"],
            "Welche beiden Werte oder Bereiche sollen verglichen werden?",
        )
        self.assertEqual(result["answer"], "Welche beiden Werte oder Bereiche sollen verglichen werden?")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_workbook_overview_clarification_stays_non_warning_without_provenance_claims(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "WORKBOOK_OVERVIEW",
                "clarification_needed": True,
                "clarification_question": "Meinen Sie eine Gesamtübersicht oder ein bestimmtes Blatt?",
            },
        ):
            result = analyst_agent.ask(
                "Gib mir eine Übersicht",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "WORKBOOK_OVERVIEW")
        self.assertTrue(result["clarification_needed"])
        self.assertEqual(
            result["clarification_question"],
            "Meinen Sie eine Gesamtübersicht oder ein bestimmtes Blatt?",
        )
        self.assertEqual(result["answer"], "Meinen Sie eine Gesamtübersicht oder ein bestimmtes Blatt?")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_rag_synthesis_clarification_stays_non_warning_without_provenance_claims(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "RAG_SYNTHESIS",
                "clarification_needed": True,
                "clarification_question": "Meinen Sie eine narrative Frage oder einen konkreten Wert?",
            },
        ):
            result = analyst_agent.ask(
                "Was steht dazu im Dokument?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "RAG_SYNTHESIS")
        self.assertTrue(result["clarification_needed"])
        self.assertEqual(
            result["clarification_question"],
            "Meinen Sie eine narrative Frage oder einen konkreten Wert?",
        )
        self.assertEqual(result["answer"], "Meinen Sie eine narrative Frage oder einen konkreten Wert?")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_sheet_navigation_clarification_stays_non_warning_without_provenance_claims(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "SHEET_NAVIGATION",
                "clarification_needed": True,
                "clarification_question": "Welche Information oder welches Blatt suchen Sie genau?",
            },
        ):
            result = analyst_agent.ask(
                "Wo finde ich das?",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "SHEET_NAVIGATION")
        self.assertTrue(result["clarification_needed"])
        self.assertEqual(
            result["clarification_question"],
            "Welche Information oder welches Blatt suchen Sie genau?",
        )
        self.assertEqual(result["answer"], "Welche Information oder welches Blatt suchen Sie genau?")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_formula_explanation_clarification_stays_non_warning_without_provenance_claims(self) -> None:
        with mock.patch.object(
            analyst_agent,
            "classify_query",
            return_value={
                "route": "FORMULA_EXPLANATION",
                "clarification_needed": True,
                "clarification_question": "Welche Zelle oder Formel soll ich erklären?",
            },
        ):
            result = analyst_agent.ask(
                "Erkläre die Formel",
                "C:/tmp/test.xlsx",
            )

        self.assertEqual(result["route_used"], "FORMULA_EXPLANATION")
        self.assertTrue(result["clarification_needed"])
        self.assertEqual(
            result["clarification_question"],
            "Welche Zelle oder Formel soll ich erklären?",
        )
        self.assertEqual(result["answer"], "Welche Zelle oder Formel soll ich erklären?")
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_empty_question_path_populates_normalized_top_level_provenance(self) -> None:
        result = analyst_agent.ask(
            "   ",
            "C:/tmp/test.xlsx",
        )

        self.assertIsNone(result["route_used"])
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertEqual(result["source_workbook"], "C:/tmp/test.xlsx")
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])

    def test_no_file_path_populates_normalized_top_level_provenance(self) -> None:
        result = analyst_agent.ask(
            "Was ist der Wert?",
            "   ",
        )

        self.assertIsNone(result["route_used"])
        self.assertFalse(result["fallback_used"])
        self.assertFalse(result["warning_state"])
        self.assertIsNone(result["source_workbook"])
        self.assertEqual(result["source_sheets"], [])
        self.assertEqual(result["source_cell_refs"], [])
        self.assertIsNone(result["confidence"])


if __name__ == "__main__":
    unittest.main()
