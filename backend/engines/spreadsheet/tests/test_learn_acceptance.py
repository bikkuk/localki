"""Phase 5.5 acceptance — spec §6, A1 to A12.

Runs entirely offline against a scripted fake chat callable and a throwaway
central DB. Nothing here needs Ollama, and nothing here may touch the
production store.

The two that matter most and could not be checked anywhere else:

  A5  a correction the user writes changes the NEXT turn. Before 5.5 the agentic
      harness read no learning at all — the legacy rag_agent path did, so the
      architecture the user will actually use was the one that forgot.
  A7  the harness, asked what a learned amount is, prints NO figure. The
      learning layer registers no fact, so 5.1's money lint redacts it — the
      enforcement is the absence of a producer, exactly as for audio.
"""

from __future__ import annotations

import unittest
from unittest import mock

from app.core.config import settings
from app.harness import audit as harness_audit
from app.harness.facts import FactStore
from app.harness.loop import build_system_prompt, run_turn
from app.learn import history, patterns, preferences, store
from app.learn.observations import SCOPES, SourceKind, record
from app.learn.normalize import normalize_key
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class ScriptedChat:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, messages, tools):
        self.calls.append({"messages": list(messages), "tools": tools})
        return self.responses.pop(0)


def _answer(text):
    return {"message": {"content": text, "tool_calls": []}}


def _tool_call(name, args):
    return {"message": {"content": "",
                        "tool_calls": [{"function": {"name": name, "arguments": args}}]}}


def _deltas(events):
    return "".join(e.get("text", "") for e in events if e["event"] == "delta")


class LearnAcceptance(_StoreCase):
    def setUp(self):
        super().setUp()
        # The loop audits every tool call; without this the sink resolves to
        # the PRODUCTION central DB and the fast-suite guard says so (A12).
        self._audit_patch = mock.patch.object(harness_audit, "_db_path",
                                              return_value=self.db)
        self._audit_patch.start()
        self.store = FactStore()

    def tearDown(self):
        self._audit_patch.stop()
        super().tearDown()

    def _book(self, times, value="6805", vendor="Telekom Deutschland GmbH",
              project_id="muster-gmbh"):
        for i in range(times):
            record(project_id, "buchung.konto", vendor, value, SourceKind.HISTORIE,
                   f"RE-{value}-{i}", observed_at=f"2026-03-{i + 1:02d}T00:00:00+00:00")

    # -- A1 ---------------------------------------------------------------

    def test_a1_identity_is_decided_by_rules_not_by_similarity(self):
        same = {normalize_key(raw) for raw in (
            "Telekom Deutschland GmbH", "TELEKOM DEUTSCHLAND GMBH",
            "Telekom Deutschland G.m.b.H.")}
        self.assertEqual(1, len(same))
        self.assertNotIn(normalize_key("Telefónica Germany GmbH & Co. OHG"), same)
        self.assertNotIn(normalize_key("Vodafone GmbH"), same)

    # -- A2 / A3 ----------------------------------------------------------

    def test_a2_below_the_threshold_there_is_no_proposal(self):
        self._book(settings.learn_min_observations - 1)
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertFalse(result.is_proposal)
        self.assertIn("erst", result.text_de)

    def test_a3_a_competing_value_names_both_counts_and_refuses_to_choose(self):
        self._book(5, value="6805")
        self._book(2, value="6815")
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.UNEINDEUTIG, result.outcome)
        self.assertIn("5-mal", result.text_de)
        self.assertIn("2-mal", result.text_de)
        self.assertIn("entscheiden", result.text_de)

    # -- A4 ---------------------------------------------------------------

    def test_a4_nothing_can_be_learned_from_the_model(self):
        from app.learn.observations import LearnInputError

        self.assertEqual({"KORREKTUR", "BESTAETIGT", "HISTORIE"},
                         {m.value for m in SourceKind})
        with self.assertRaises(LearnInputError):
            record("muster-gmbh", "buchung.konto", "Telekom GmbH", "6805", "MODELL", "x")
        # The AST guard proving no literal smuggles one in lives in
        # test_learn_no_facts.py and runs in the same suite.

    # -- A5 ---------------------------------------------------------------

    def test_a5_a_correction_changes_the_next_turn(self):
        question = "Fassen Sie den Stand der Muster GmbH zusammen."

        first = ScriptedChat([_answer("Der Stand ist unveraendert.")])
        list(run_turn("muster-gmbh", question, FactStore(), chat=first))
        prompt_before = first.calls[0]["messages"][0]["content"]

        preferences.record_from_correction(
            "muster-gmbh", "Nenne bei jeder Zusammenfassung die Mandantennummer.",
            "zusammenfassungen", "korrektur-1", 3)

        second = ScriptedChat([_answer("Der Stand ist unveraendert.")])
        list(run_turn("muster-gmbh", question, FactStore(), chat=second))
        prompt_after = second.calls[0]["messages"][0]["content"]

        self.assertNotEqual(prompt_before, prompt_after)
        self.assertNotIn("Mandantennummer", prompt_before)
        self.assertIn("Mandantennummer", prompt_after)

    # -- A6 ---------------------------------------------------------------

    def test_a6_a_money_figure_is_refused_at_write_and_again_at_injection(self):
        self.assertIsNone(preferences.record_from_correction(
            "muster-gmbh", "Der offene Betrag beträgt 12.480 €.", "", "k", 1))
        # ...and a row that got in behind the write gate is still dropped.
        store.insert_preference("muster-gmbh", "Der offene Betrag beträgt 12.480 €.",
                                "", "direkt", 9)
        self.assertNotIn("12.480", build_system_prompt("muster-gmbh"))

    # -- A7 ---------------------------------------------------------------

    def test_a7_the_tool_registers_nothing_and_the_lint_redacts_the_figure(self):
        # A learned Konto is a proposal, not a measurement. If the model copies
        # a figure out of one, no placeholder backs it, so it is redacted.
        self._book(4, value="6805")
        chat = ScriptedChat([
            _tool_call("learn.lookup_pattern", {"bezeichnung": "Telekom Deutschland GmbH"}),
            _answer("Der offene Betrag betraegt 12.480,00 €."),
            _answer("Der offene Betrag betraegt 12.480,00 €."),
        ])
        events = list(run_turn("muster-gmbh", "Wie hoch ist der offene Betrag?",
                               self.store, chat=chat))
        self.assertEqual([], self.store.all(), "the learning layer registered a fact")
        text = _deltas(events)
        self.assertNotIn("12.480", text)
        self.assertIn("Zahl entfernt", text)

    def test_a7b_a_proposal_still_reaches_the_model_with_its_count(self):
        self._book(4, value="6805")
        chat = ScriptedChat([
            _tool_call("learn.lookup_pattern", {"bezeichnung": "TELEKOM DEUTSCHLAND GMBH"}),
            _answer("Bitte bestaetigen Sie die Zuordnung."),
        ])
        list(run_turn("muster-gmbh", "Wie wurde Telekom bisher gebucht?",
                      self.store, chat=chat))
        tool_message = chat.calls[-1]["messages"][-1]
        self.assertEqual("tool", tool_message["role"])
        self.assertIn("6805", tool_message["content"])
        self.assertIn("4-mal", tool_message["content"])

    # -- A8 ---------------------------------------------------------------

    def test_a8_the_prompt_stays_bounded_however_much_is_learned(self):
        for i in range(settings.learn_max_preferences * 5):
            store.insert_preference("muster-gmbh", f"Gespeicherte Lernregel {i} beachten.",
                                    "", f"k{i}", 1)
        prompt = build_system_prompt("muster-gmbh")
        self.assertLessEqual(len(preferences.active_texts("muster-gmbh")),
                             settings.learn_max_preferences)
        self.assertLess(len(prompt), settings.ollama_num_ctx * 3)

    # -- A9 ---------------------------------------------------------------

    def test_a9_one_mandant_never_sees_another(self):
        self._book(5, project_id="mueller-gmbh")
        preferences.record_from_correction("mueller-gmbh", "Immer die Mandantennummer.",
                                           "", "k", 1)
        self.assertEqual(
            patterns.KEIN_TREFFER,
            patterns.lookup("schmidt-gmbh", "buchung.konto",
                            "Telekom Deutschland GmbH").outcome)
        self.assertNotIn("Mandantennummer", build_system_prompt("schmidt-gmbh"))

    # -- A10 --------------------------------------------------------------

    def test_a10_reimporting_a_batch_changes_no_count(self):
        from pathlib import Path

        csv_path = Path(self._tmp.name) / "b.csv"
        csv_path.write_text(
            "lieferant;konto;beleg_datum;beleg_nr\n"
            "Telekom Deutschland GmbH;6805;2026-03-14;RE-1\n"
            "TELEKOM DEUTSCHLAND GMBH;6805;2026-03-15;RE-2\n"
            "Telekom Deutschland G.m.b.H.;6805;2026-03-16;RE-3\n",
            encoding="utf-8")
        history.import_csv("muster-gmbh", csv_path, "2026-Q1")
        before = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom GmbH")
        history.import_csv("muster-gmbh", csv_path, "2026-Q1")
        after = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(3, after.pattern.n)
        self.assertEqual(patterns.EINDEUTIG, after.outcome)
        self.assertEqual(patterns.KEIN_TREFFER, before.outcome)  # "Telekom GmbH" is not it

    # -- A11 --------------------------------------------------------------

    def test_a11_a_mixed_key_space_refuses_instead_of_miscounting(self):
        self._book(5)
        store.insert_observation("muster-gmbh", "buchung.konto",
                                 "Telekom Deutschland GmbH", "telekom deutschland gmbh",
                                 0, "6805", "HISTORIE", "alt")
        result = patterns.lookup("muster-gmbh", "buchung.konto", "Telekom Deutschland GmbH")
        self.assertEqual(patterns.VERSION_KONFLIKT, result.outcome)
        self.assertIn("recompute_learned_keys", result.text_de)

    # -- shape ------------------------------------------------------------

    def test_the_scopes_are_still_the_four_the_specs_named(self):
        """A closed set: a new scope is a deliberate edit here, never a side effect.

        buchung.gegenkonto joined in 5.7a — a DATEV row needs a Gegenkonto, and
        learning it per vendor is the only way to get one without the app making
        an accounting judgment it has no authority to make (5.7a D4).
        """
        self.assertEqual(
            {"buchung.konto", "buchung.gegenkonto", "buchung.bu_schluessel",
             "ablage.mandant"},
            set(SCOPES))


if __name__ == "__main__":
    unittest.main()
