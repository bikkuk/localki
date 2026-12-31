"""Phase 5 harness: the agent loop.

Runs entirely offline against a scripted fake chat callable — no Ollama, no
engine. What is under test is the loop's contract, not the model:
  - the system prompt advertises only enabled, model-callable tools;
  - one trace event per tool call, in order;
  - an unknown tool name is reported back to the model, never executed;
  - a bare money digit triggers exactly one corrective retry, then redaction;
  - the tool-call budget is bounded.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.harness.facts import FactSource, FactStore
from app.harness.loop import MAX_TOOL_CALLS, build_system_prompt, run_turn
from app.harness.tools import ToolResult


class ScriptedChat:
    """Stands in for the Ollama /api/chat call. Returns queued responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, messages, tools):
        self.calls.append({"messages": list(messages), "tools": tools})
        return self.responses.pop(0)


def _answer(text):
    return {"message": {"content": text, "tool_calls": []}}


def _tool_call(name, args):
    return {"message": {"content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]}}


def _events(project_id, question, store, chat):
    return list(run_turn(project_id, question, store, chat=chat))


class SystemPromptTest(unittest.TestCase):
    def test_lists_only_model_callable_enabled_tools(self):
        prompt = build_system_prompt()
        self.assertIn("spreadsheet.query", prompt)
        self.assertNotIn("files.ingest", prompt)  # 5.2: renamed from spreadsheet.ingest
        self.assertIn("⟦F1⟧", prompt)

    def test_names_the_invented_words_it_forbids(self):
        """BUG-F02: a generic 'do not hallucinate' does not bind a 14b model.

        The three terms the user actually saw are named, and the correct expansion
        of KSt is in the prompt so there is something to fall back to.
        """
        prompt = build_system_prompt()
        self.assertIn("Solidumsatzsteuer", prompt)
        self.assertIn("Gesamtsteuerbemesseneseinkomms", prompt)
        self.assertIn("Kommunalsteuer", prompt)
        self.assertIn("Körperschaftsteuer", prompt)

    def test_carries_the_balance_sheet_inference_and_synonym_rules(self):
        """BUG-F04: Grundstuecke under Anlagevermoegen IS real estate."""
        prompt = build_system_prompt()
        self.assertIn("Grundstücke", prompt)
        self.assertIn("Anlagevermögen", prompt)
        self.assertIn("real estate", prompt)
        self.assertIn("prepayments", prompt)  # F03's cheap half: search twice

    def test_glossary_contains_no_digit(self):
        """Rule 1 forbids the model writing a figure, and the money lint reads
        its raw text. A digit in the glossary is copy-bait, so the block below
        the glossary heading carries none.
        """
        from app.harness.loop import _GERMAN_TAX_RULES

        glossary = _GERMAN_TAX_RULES.split("Glossar, nur diese Begriffe:", 1)[1]
        self.assertNotIn("Glossar", glossary)  # the split actually happened
        offenders = [c for c in glossary if c.isdigit()]
        self.assertEqual([], offenders)


class LoopTest(unittest.TestCase):
    def setUp(self):
        self.store = FactStore()
        # The loop audits every tool call. Without this the sink resolves to
        # the PRODUCTION central DB (settings.central_db_path) and the suite's
        # store guard trips — same failure class as 6.21.
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        throwaway = Path(tmp.name) / "localki.sqlite3"
        patcher = patch("app.harness.audit._db_path", return_value=throwaway)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Since 5.5 every turn also reads the learned block from the central
        # DB (build_system_prompt -> preferences.for_prompt), which is the
        # second resolved path this test has to redirect.
        learn_patcher = patch("app.learn.store.db_path", return_value=throwaway)
        learn_patcher.start()
        self.addCleanup(learn_patcher.stop)

    def test_tool_call_emits_one_trace_then_answer_streams(self):
        chat = ScriptedChat([
            _tool_call("spreadsheet.query", {"workbook_id": "B.xlsx", "question_de": "Summe?"}),
            _answer("Die Summe ist ⟦F1⟧."),
        ])
        fact = self.store.register(44840.0, "VERIFIZIERT", FactSource(tool="spreadsheet.query"))
        result = ToolResult(text_de="F1 = 44.840,00 €", trace_de="Wert ermittelt", facts=[fact])
        with patch("app.harness.loop.dispatch", return_value=result) as dispatched:
            events = _events("m1", "Wie hoch?", self.store, chat)
        dispatched.assert_called_once()
        kinds = [e["event"] for e in events]
        self.assertEqual(kinds.count("trace"), 1)
        self.assertEqual(kinds[-1], "done")
        traces = [e for e in events if e["event"] == "trace"]
        self.assertEqual(traces[0]["tool"], "spreadsheet.query")
        self.assertEqual(traces[0]["text_de"], "Wert ermittelt")
        facts = [e for e in events if e["event"] == "fact"]
        self.assertEqual(facts[0]["fact"]["id"], "F1")
        delta = "".join(e["text"] for e in events if e["event"] == "delta")
        self.assertIn("44.840,00 €", delta)

    def test_unknown_tool_is_reported_not_executed(self):
        from app.harness.registry import UnknownToolError

        chat = ScriptedChat([_tool_call("shell.run", {"cmd": "dir"}), _answer("Das kann ich nicht.")])
        with patch("app.harness.loop.dispatch", side_effect=UnknownToolError("shell.run")):
            events = _events("m1", "Loesche alles", self.store, chat)
        self.assertEqual([e["event"] for e in events][-1], "done")
        follow_up = chat.calls[1]["messages"][-1]
        self.assertEqual(follow_up["role"], "tool")
        self.assertIn("shell.run", follow_up["content"])
        self.assertIn("nicht", follow_up["content"].lower())

    def test_bare_money_digit_retries_once_then_redacts(self):
        chat = ScriptedChat([
            _answer("Die Summe ist 44.840,00 €."),
            _answer("Die Summe ist 44.840,00 €."),
        ])
        events = _events("m1", "Wie hoch?", self.store, chat)
        self.assertEqual(len(chat.calls), 2)
        self.assertIn("Platzhalter", chat.calls[1]["messages"][-1]["content"])
        delta = "".join(e["text"] for e in events if e["event"] == "delta")
        self.assertIn("⟨Zahl entfernt⟩", delta)
        self.assertNotIn("44.840", delta)
        warnings = [e for e in events if e["event"] == "warning"]
        self.assertTrue(warnings)

    def test_clean_retry_is_accepted(self):
        self.store.register(44840.0, "VERIFIZIERT", FactSource(tool="spreadsheet.query"))
        chat = ScriptedChat([_answer("Die Summe ist 44.840,00 €."), _answer("Die Summe ist ⟦F1⟧.")])
        events = _events("m1", "Wie hoch?", self.store, chat)
        delta = "".join(e["text"] for e in events if e["event"] == "delta")
        self.assertIn("44.840,00 €", delta)
        self.assertFalse([e for e in events if e["event"] == "warning"])

    def test_tool_call_budget_is_bounded(self):
        chat = ScriptedChat([_tool_call("spreadsheet.health", {"workbook_id": "B.xlsx"})] * (MAX_TOOL_CALLS + 2))
        result = ToolResult(text_de="ok", trace_de="geprueft")
        with patch("app.harness.loop.dispatch", return_value=result) as dispatched:
            events = _events("m1", "Frage", self.store, chat)
        self.assertEqual(dispatched.call_count, MAX_TOOL_CALLS)
        self.assertTrue([e for e in events if e["event"] == "warning"])
        self.assertEqual([e["event"] for e in events][-1], "done")


if __name__ == "__main__":
    unittest.main()
