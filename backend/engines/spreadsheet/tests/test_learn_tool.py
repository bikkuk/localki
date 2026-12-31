"""The tool and the prompt block — a proposal reaches the model, a fact never does."""
import unittest
from unittest import mock

from app.core.config import settings
from app.harness import loop, registry, tools
from app.harness.facts import FactStore
from app.harness.tools import ToolContext
from app.learn import patterns, preferences
from app.learn.observations import SourceKind, record
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class _ToolCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self.store = FactStore()
        self.ctx = ToolContext(project_id="muster-gmbh", store=self.store)

    def book(self, times=3, value="6805", vendor="Telekom Deutschland GmbH"):
        for i in range(times):
            record("muster-gmbh", "buchung.konto", vendor, value,
                   SourceKind.HISTORIE, f"RE-{value}-{i}",
                   observed_at=f"2026-03-{i + 1:02d}T09:00:00+00:00")


class TestTheTool(_ToolCase):
    def test_it_is_in_the_registry_and_the_model_may_call_it(self):
        names = [spec.name for spec in registry.model_tools()]
        self.assertIn("learn.lookup_pattern", names)
        spec = next(s for s in registry.REGISTRY if s.name == "learn.lookup_pattern")
        self.assertIn("VORSCHLAG", spec.description_de)
        self.assertIn("nie als", spec.description_de)

    def test_an_unknown_vendor_gets_a_refusal_not_a_guess(self):
        result = tools.lookup_pattern({"bezeichnung": "Unbekannt GmbH"}, self.ctx)
        self.assertEqual("warn", result.tick)
        self.assertIn("noch nichts bestaetigt", result.text_de)
        self.assertEqual([], self.store.all())

    def test_a_known_vendor_gets_the_value_with_its_count(self):
        self.book(times=4)
        result = tools.lookup_pattern({"bezeichnung": "Telekom Deutschland G.m.b.H."},
                                      self.ctx)
        self.assertIn("6805", result.text_de)
        self.assertIn("4-mal", result.text_de)
        self.assertIn("keine gepr", result.text_de)
        self.assertIn("4 bestaetigte", result.trace_de)

    def test_a_missing_bezeichnung_refuses(self):
        result = tools.lookup_pattern({}, self.ctx)
        self.assertEqual("warn", result.tick)
        self.assertIn("Bezeichnung", result.text_de)

    def test_it_registers_no_fact_in_any_branch(self):
        self.book(times=4)                                   # EINDEUTIG
        tools.lookup_pattern({"bezeichnung": "Telekom Deutschland GmbH"}, self.ctx)
        self.book(times=2, value="6815")                     # UNEINDEUTIG
        tools.lookup_pattern({"bezeichnung": "Telekom Deutschland GmbH"}, self.ctx)
        tools.lookup_pattern({"bezeichnung": "Unbekannt GmbH"}, self.ctx)   # KEIN_TREFFER
        tools.lookup_pattern({}, self.ctx)                                  # kein Argument
        self.assertEqual([], self.store.all())

    def test_an_ambiguous_result_reaches_the_model_as_a_warning(self):
        self.book(times=4, value="6805")
        self.book(times=2, value="6815")
        result = tools.lookup_pattern({"bezeichnung": "Telekom Deutschland GmbH"}, self.ctx)
        self.assertEqual("warn", result.tick)
        self.assertIn("6815", result.text_de)

    def test_it_cannot_read_another_mandants_history(self):
        self.book(times=5)
        other = ToolContext(project_id="andere-gmbh", store=FactStore())
        result = tools.lookup_pattern({"bezeichnung": "Telekom Deutschland GmbH"}, other)
        self.assertNotIn("6805", result.text_de)


class TestThePromptBlock(_ToolCase):
    def test_without_a_project_the_prompt_is_what_it_always_was(self):
        prompt = loop.build_system_prompt()
        self.assertIn("Steuerberaterin", prompt)
        self.assertNotIn("frueheren Korrekturen", prompt)

    def test_a_correction_shows_up_in_the_next_turns_prompt(self):
        preferences.record_from_correction(
            "muster-gmbh", "Nenne bei Berichten immer die Mandantennummer.",
            "berichte", "korrektur-1", 2)
        prompt = loop.build_system_prompt("muster-gmbh")
        self.assertIn("frueheren Korrekturen", prompt)
        self.assertIn("Mandantennummer", prompt)

    def test_one_mandants_preference_never_enters_anothers_prompt(self):
        preferences.record_from_correction("muster-gmbh", "Immer die Mandantennummer.",
                                           "", "k", 1)
        self.assertNotIn("Mandantennummer", loop.build_system_prompt("andere-gmbh"))

    def test_a_broken_learning_layer_never_costs_the_user_her_prompt(self):
        with mock.patch.object(preferences, "for_prompt", side_effect=RuntimeError("weg")):
            prompt = loop.build_system_prompt("muster-gmbh")
        self.assertIn("Steuerberaterin", prompt)

    def test_the_prompt_stays_inside_the_context_budget_at_the_cap(self):
        # A8: the caps are what keep the learned block from crowding out the
        # tool schemas as the store grows.
        from app.core.ollama_guard import assert_prompt_fit

        long_rule = "B" * (settings.learn_max_preference_chars // 4)
        for i in range(settings.learn_max_preferences * 3):
            preferences.record_from_correction("muster-gmbh", f"{long_rule} {i}",
                                               "", f"k{i}", 1)
        prompt = loop.build_system_prompt("muster-gmbh")
        budget_chars = settings.ollama_num_ctx * 3   # ~3 chars per token, generous
        self.assertLess(len(prompt), budget_chars)
        assert_prompt_fit({"prompt_eval_count": len(prompt) // 3},
                          settings.ollama_num_ctx, "test.learn")


if __name__ == "__main__":
    unittest.main()
