"""Phase 5 harness: the tool registry is the whole authority surface.

Contract (spec 4, 5, 10):
  - Six tools, nothing else dispatchable. An unknown name raises rather than
    executing anything.
  - Unbuilt functions are HIDDEN, not refused: a disabled entry appears in
    neither the model's tool schemas nor the empty state.
  - No handler may reach the shell or execute generated code.
  - A VERIFIED engine answer registers exactly one fact carrying its cells;
    a REFUSED answer registers none.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from unittest.mock import patch

from app.harness import registry as registry_module
from app.harness.facts import FactStore
from app.harness.registry import (
    REGISTRY,
    ToolContext,
    UnknownToolError,
    dispatch,
    empty_state_lines,
    model_tools,
    ollama_tool_schemas,
)

HARNESS_DIR = Path(registry_module.__file__).resolve().parent
FORBIDDEN = {"subprocess", "eval", "exec", "importlib", "pty", "popen"}


class RegistryShapeTest(unittest.TestCase):
    def test_exactly_the_ten_specified_tools(self):
        """Adding a tool advertises a capability, so it must be a deliberate edit.

        Ten since 5.7a added datev.export_stapel; nine since 5.5 added
        learn.lookup_pattern; eight since 5.4 added documents.audio_minutes;
        seven since 5.3 added documents.beleg_fields; six before that.
        """
        self.assertEqual(
            sorted(spec.name for spec in REGISTRY),
            [
                "datev.export_stapel",
                "documents.audio_minutes",
                "documents.beleg_fields",
                "documents.search",
                "facts.derive",
                "files.ingest",
                "learn.lookup_pattern",
                "spreadsheet.health",
                "spreadsheet.list_workbooks",
                "spreadsheet.query",
            ],
        )

    def test_ingest_is_not_model_callable(self):
        self.assertNotIn("files.ingest", [spec.name for spec in model_tools()])

    def test_schemas_are_well_formed_for_ollama(self):
        for schema in ollama_tool_schemas():
            self.assertEqual(schema["type"], "function")
            self.assertIn("name", schema["function"])
            self.assertIn("description", schema["function"])
            self.assertEqual(schema["function"]["parameters"]["type"], "object")

    def test_disabled_tool_is_invisible_everywhere(self):
        target = REGISTRY[0]
        with patch.object(target, "enabled", False):
            names = [s["function"]["name"] for s in ollama_tool_schemas()]
            self.assertNotIn(target.name, names)
            self.assertNotIn(target.empty_state_de, empty_state_lines())

    def test_empty_state_lines_come_only_from_user_initiable_tools(self):
        lines = empty_state_lines()
        self.assertTrue(lines)
        for line in lines:
            self.assertNotIn("⟦", line)
            self.assertNotIn("_", line)  # no tool identifiers leak into her screen

    def test_unknown_tool_refuses(self):
        ctx = ToolContext(project_id="test-mandant", store=FactStore())
        with self.assertRaises(UnknownToolError):
            dispatch("shell.run", {"cmd": "dir"}, ctx)


class NoShellTest(unittest.TestCase):
    def test_no_harness_module_can_reach_the_shell(self):
        offenders = []
        for path in sorted(HARNESS_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".")[0] in FORBIDDEN:
                            offenders.append(f"{path.name}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.split(".")[0] in FORBIDDEN:
                        offenders.append(f"{path.name}: from {node.module}")
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if node.func.id in {"eval", "exec"}:
                        offenders.append(f"{path.name}: {node.func.id}()")
                elif isinstance(node, ast.Attribute) and node.attr == "system":
                    offenders.append(f"{path.name}: os.system")
        self.assertEqual(offenders, [])

    def test_dispatch_table_is_exactly_the_registry(self):
        self.assertEqual(
            sorted(registry_module._HANDLERS),  # noqa: SLF001 - the point of the test
            sorted(spec.name for spec in REGISTRY),
        )


class QueryToolFactTest(unittest.TestCase):
    def setUp(self):
        self.ctx = ToolContext(project_id="test-mandant", store=FactStore())

    def _fake_response(self, status: str, value=None):
        from app.api.routes.spreadsheet import EvidenceItem, QueryResponse

        return QueryResponse(
            status=status,
            answer_de="Antwort.",
            value=value,
            evidence=[EvidenceItem(sheet="Sales", cell_ref="E2", raw_value="1")],
            warnings=[] if status == "VERIFIED" else ["Blatt unvollstaendig."],
            route_used="AGGREGATION",
            selected_sheet="Sales",
            sql="SELECT 1",
        )

    def test_verified_answer_registers_one_fact_with_cells(self):
        with patch("app.harness.tools.query_workbook", return_value=self._fake_response("VERIFIED", 44840.0)):
            result = dispatch("spreadsheet.query",
                              {"workbook_id": "Bilanz.xlsx", "question_de": "Summe?"}, self.ctx)
        self.assertEqual(len(result.facts), 1)
        fact = result.facts[0]
        self.assertEqual(fact.badge, "VERIFIZIERT")
        self.assertEqual(fact.source.cells, ("E2",))
        self.assertEqual(fact.source.sheet, "Sales")
        self.assertIn("F1", result.text_de)

    def test_refused_answer_registers_no_fact_and_warns(self):
        with patch("app.harness.tools.query_workbook", return_value=self._fake_response("REFUSED")):
            result = dispatch("spreadsheet.query",
                              {"workbook_id": "Bilanz.xlsx", "question_de": "Summe?"}, self.ctx)
        self.assertEqual(result.facts, [])
        self.assertEqual(result.tick, "warn")
        self.assertTrue(result.warnings)


class CallerGateTest(unittest.TestCase):
    """The model may not read files. Enforced by the dispatcher, not by
    omission from the prompt (spec §8 G1)."""

    def setUp(self):
        self.ctx = ToolContext(project_id="muster-gmbh", store=FactStore())

    def test_the_model_cannot_dispatch_the_ingest_tool(self):
        with self.assertRaises(UnknownToolError):
            dispatch("files.ingest", {"path": "x.xlsx", "file_name": "x.xlsx"},
                     self.ctx, caller="model")

    def test_the_model_is_the_default_caller(self):
        # loop.py calls dispatch() with no caller argument; the safe value wins.
        with self.assertRaises(UnknownToolError):
            dispatch("files.ingest", {"path": "x.xlsx", "file_name": "x.xlsx"}, self.ctx)

    def test_a_user_path_may_dispatch_the_ingest_tool(self):
        from app.core.intake import IntakeOutcome

        outcome = IntakeOutcome(kind="spreadsheet", file_name="x.xlsx", status="OK",
                                text_de="x.xlsx eingelesen.", trace_de="x.xlsx eingelesen")
        with patch("app.harness.tools.ingest_path", return_value=outcome):
            result = dispatch("files.ingest", {"path": "x.xlsx", "file_name": "x.xlsx"},
                              self.ctx, caller="user")
        self.assertEqual(result.outcome, outcome)
        self.assertEqual(result.text_de, "x.xlsx eingelesen.")

    def test_model_callable_tools_work_for_both_callers(self):
        for caller in ("model", "user"):
            with patch("app.harness.tools.get_knowledge_service") as service:
                service.return_value.search.return_value = []
                result = dispatch("documents.search", {"query": "Umsatz"},
                                  self.ctx, caller=caller)
            self.assertEqual(result.tick, "warn", caller)


if __name__ == "__main__":
    unittest.main()
