"""Intake wiring: the loader, the thread-local, and the German announcement."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.audio import store
from engines.spreadsheet.tests.audio_fixtures import FakeWhisperModel, fake_transcript


def _wav(directory: Path, name: str = "besprechung.wav") -> Path:
    path = directory / name
    path.write_bytes(b"RIFF____WAVEfmt ")
    return path


class TestLoaderHandsOverTheTranscript(unittest.TestCase):
    def test_audio_loads_as_text_and_parks_its_segments(self):
        from core.ai_core.memory.document_loader import (
            DocumentLoader,
            take_last_audio_transcript,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = _wav(Path(tmp))
            with mock.patch("app.audio.models.load_model",
                            return_value=FakeWhisperModel()):
                doc_type, text = DocumentLoader.load(path)

        self.assertEqual("audio", doc_type)
        self.assertIn("Dauerfristverlängerung", text)
        transcript = take_last_audio_transcript()
        self.assertIsNotNone(transcript)
        self.assertEqual(5, len(transcript.segments))
        # Taking it clears it.
        self.assertIsNone(take_last_audio_transcript())

    def test_a_later_document_never_inherits_the_previous_recording(self):
        """The 5.3 thread-local leak, which an audio thread-local reintroduces
        verbatim unless load() clears it on entry. A recording nobody consumed
        would otherwise be recorded as the NEXT document's provenance —
        timestamps into an audio file that document has nothing to do with."""
        from core.ai_core.memory.document_loader import (
            DocumentLoader,
            take_last_audio_transcript,
        )

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("app.audio.models.load_model",
                            return_value=FakeWhisperModel()):
                DocumentLoader.load(_wav(Path(tmp)))   # deliberately NOT taken

            plain = Path(tmp) / "notiz.txt"
            plain.write_text("Eine ganz gewoehnliche Textdatei.", encoding="utf-8")
            DocumentLoader.load(plain)

        self.assertIsNone(take_last_audio_transcript())

    def test_the_openai_whisper_stub_is_gone(self):
        """It could not reach this machine's GPU and returned no timestamps."""
        import core.ai_core.memory.document_loader as loader

        source = Path(loader.__file__).read_text(encoding="utf-8")
        self.assertNotIn("whisper.load_model", source)
        self.assertNotIn("openai-whisper not installed", source)


class TestIntakeAnnouncement(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.db = self.dir / "localki.sqlite3"
        from app.core import central_db

        central_db.run_migrations(self.db, app_build="test")
        self._patch = mock.patch.object(store, "db_path", return_value=self.db)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        # 5.11a put an archive copy in front of every ingest, so ingest_path now
        # resolves TWO more paths. Both need redirecting or the store guard
        # (rightly) reports this test reaching production — PROJECT.md §6.24.
        from app.core import archive

        for name, wert in (("db_path", self.db), ("app_home", self.dir)):
            patch = mock.patch.object(archive, name, return_value=wert)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self._tmp.cleanup)

    def _ingest(self, transcript=None, chunks=3):
        from app.core import intake

        path = _wav(self.dir)
        record = {"status": "ok", "chunk_count": chunks}
        service = mock.Mock()
        service.ingest_file.return_value = record

        with mock.patch("app.core.services.get_knowledge_service", return_value=service), \
             mock.patch("core.ai_core.memory.document_loader.take_last_audio_transcript",
                        return_value=transcript if transcript is not None else fake_transcript()):
            return intake.ingest_path("muster-gmbh", path)

    def test_the_announcement_names_the_length_and_the_notes(self):
        outcome = self._ingest()
        self.assertEqual("OK", outcome.status)
        self.assertIn("Aufnahme", outcome.text_de)
        self.assertIn("Notiz(en) mit Zeitmarke", outcome.trace_de)
        self.assertIn("Sprachabschnitt(e)", outcome.trace_de)

    def test_a_non_german_recording_says_which_language_was_heard(self):
        """D7: the stub's hardcoded German would have transcribed the US
        client's English call as garbled German and said nothing about it."""
        english = fake_transcript()
        object.__setattr__(english, "language", "en")
        outcome = self._ingest(english)
        self.assertIn("gesprochene Sprache: en", outcome.text_de)

    def test_the_recording_is_persisted_with_its_path(self):
        self._ingest()
        info = store.media_info("muster-gmbh", "besprechung.wav")
        self.assertTrue(info["source_path"].endswith("besprechung.wav"))
        self.assertEqual(3, len(store.read_items("muster-gmbh", "besprechung.wav")))

    def test_a_document_that_is_not_audio_is_unaffected(self):
        from app.core import intake

        service = mock.Mock()
        service.ingest_file.return_value = {"status": "ok", "chunk_count": 2}
        plain = self.dir / "notiz.txt"
        plain.write_text("Text", encoding="utf-8")
        with mock.patch("app.core.services.get_knowledge_service", return_value=service):
            outcome = intake.ingest_path("muster-gmbh", plain)
        self.assertNotIn("Aufnahme", outcome.text_de)
        self.assertEqual([], store.list_documents("muster-gmbh"))

    def test_a_failed_persist_never_costs_the_user_the_document(self):
        from app.core import intake

        service = mock.Mock()
        service.ingest_file.return_value = {"status": "ok", "chunk_count": 3}
        with mock.patch("app.core.services.get_knowledge_service", return_value=service), \
             mock.patch("core.ai_core.memory.document_loader.take_last_audio_transcript",
                        return_value=fake_transcript()), \
             mock.patch.object(store, "save_document", side_effect=RuntimeError("disk")):
            outcome = intake.ingest_path("muster-gmbh", _wav(self.dir))
        self.assertEqual("OK", outcome.status)


if __name__ == "__main__":
    unittest.main()
