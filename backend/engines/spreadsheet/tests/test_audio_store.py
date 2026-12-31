"""Persistence and the tool over it — per Mandant, idempotent, and factless."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.audio import minutes as audio_minutes
from app.audio import store
from app.harness.facts import FactStore
from app.harness.tools import ToolContext
from engines.spreadsheet.tests.audio_fixtures import fake_transcript


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "localki.sqlite3"
        from app.core import central_db

        central_db.run_migrations(self.db, app_build="test")
        # The resolved path, not settings.app_home: central_db_path is
        # resolved once at construction (5.2's lesson, caught by the guard).
        self._patch = mock.patch.object(store, "db_path", return_value=self.db)
        self._patch.start()

        self.transcript = fake_transcript()
        self.items = audio_minutes.extract(self.transcript.segments)
        store.save_document("muster-gmbh", "besprechung.mp3", "C:/audio/besprechung.mp3",
                            self.transcript, self.items)

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()


class TestAudioStore(_StoreCase):
    def test_segments_and_items_round_trip(self):
        segments = store.read_segments("muster-gmbh", "besprechung.mp3")
        self.assertEqual(5, len(segments))
        self.assertIn("Dauerfristverlängerung", segments[1].text)
        items = store.read_items("muster-gmbh", "besprechung.mp3")
        self.assertEqual({"ENTSCHEIDUNG", "FRIST", "AUFGABE"}, {i.kind for i in items})

    def test_the_media_row_keeps_the_path_so_the_user_can_press_play(self):
        info = store.media_info("muster-gmbh", "besprechung.mp3")
        self.assertEqual("C:/audio/besprechung.mp3", info["source_path"])
        self.assertEqual("de", info["language"])
        self.assertGreater(info["duration_s"], 0)

    def test_re_ingesting_replaces_rather_than_duplicates(self):
        store.save_document("muster-gmbh", "besprechung.mp3", "C:/audio/besprechung.mp3",
                            self.transcript, self.items)
        self.assertEqual(5, len(store.read_segments("muster-gmbh", "besprechung.mp3")))
        self.assertEqual(len(self.items), len(store.read_items("muster-gmbh", "besprechung.mp3")))
        self.assertEqual(["besprechung.mp3"], store.list_documents("muster-gmbh"))

    def test_another_mandant_sees_nothing(self):
        self.assertEqual([], store.read_segments("schmidt-gmbh", "besprechung.mp3"))
        self.assertEqual([], store.read_items("schmidt-gmbh", "besprechung.mp3"))
        self.assertEqual({}, store.media_info("schmidt-gmbh", "besprechung.mp3"))

    def test_a_stored_item_still_quotes_a_stored_segment(self):
        """The gate has to survive the round trip, or the quote is unbacked."""
        segments = store.read_segments("muster-gmbh", "besprechung.mp3")
        for item in store.read_items("muster-gmbh", "besprechung.mp3"):
            self.assertTrue(audio_minutes.verify_item(item, segments))


class TestAudioMinutesTool(_StoreCase):
    def _run(self, args=None, project="muster-gmbh"):
        from app.harness import tools

        self.facts = FactStore()
        return tools.audio_minutes(
            args or {"document_id": "besprechung.mp3"},
            ToolContext(project_id=project, store=self.facts),
        )

    def test_the_tool_returns_quotes_with_timestamps(self):
        result = self._run()
        self.assertIn("Dauerfristverlängerung", result.text_de)
        self.assertRegex(result.text_de, r"\[\d\d:\d\d\]")
        self.assertIn("Frau Schmidt", result.text_de)

    def test_the_tool_registers_no_fact_whatsoever(self):
        """Spec D3. This is the assertion the whole modality rests on."""
        result = self._run()
        self.assertEqual([], result.facts)
        self.assertEqual([], self.facts.all())
        # ...and therefore nothing for the model to substitute a digit into.
        self.assertNotIn("⟦F", result.text_de)

    def test_the_tool_says_out_loud_that_a_spoken_figure_is_not_verified(self):
        text = self._run().text_de
        self.assertIn("nicht geprueft", text)
        self.assertIn("Betrag", text)

    def test_a_kind_filter_narrows_the_list(self):
        result = self._run({"document_id": "besprechung.mp3", "kind": "FRIST"})
        self.assertIn("10. März", result.text_de)
        self.assertNotIn("Frau Schmidt", result.text_de)

    def test_an_unknown_recording_warns_in_german(self):
        result = self._run({"document_id": "gibt-es-nicht.mp3"})
        self.assertEqual("warn", result.tick)
        self.assertIn("keine Aufnahme", result.text_de)

    def test_another_mandant_gets_nothing(self):
        result = self._run(project="schmidt-gmbh")
        self.assertEqual("warn", result.tick)
        self.assertNotIn("Dauerfristverlängerung", result.text_de)

    def test_a_figure_copied_out_of_the_recording_reaches_the_user_redacted(self):
        """Spec A4, end to end, and the reason D3 needed no new machinery.

        The model is handed the tool output and answers with the amount it
        heard. Because audio registered no fact, that digit is not backed by
        a placeholder, so 5.1's lint — which runs on RAW model text — redacts
        it. Nothing audio-specific enforces this; the absence of a fact
        producer does.
        """
        from app.harness import compose

        self._run()
        answer = compose.compose(
            "Laut der Aufnahme betraegt der offene Betrag 12.480 Euro.", self.facts
        )
        self.assertFalse(answer.clean)
        self.assertIn("12.480", answer.defects)
        rendered = "".join(s.get("text", "") for s in answer.segments)
        self.assertNotIn("12.480", rendered)
        self.assertIn(compose.REDACTED_TOKEN, rendered)


if __name__ == "__main__":
    unittest.main()
