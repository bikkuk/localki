"""Acceptance: the real large-v3 model against real German speech.

Opt-in, because it needs the 3 GB weights and (ideally) the GPU:

    set LOCALKI_RUN_API_REGRESSION=1
    backend\\.venv\\Scripts\\python -m unittest \\
        engines.spreadsheet.tests.test_audio_acceptance -v

The audio is *synthesised* (Piper, `de_DE-thorsten-medium`) rather than
recorded: no assistant may open the user's files and none of her recordings may
be committed. The sentences are the same GROUND_TRUTH the unit tests build
their fake transcript from, so the two halves cannot drift.
"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.audio import minutes as audio_minutes
from app.audio import models as asr_models
from app.audio import store
from app.audio import transcribe as audio_transcribe
from engines.spreadsheet.tests import audio_fixtures

RUN = os.environ.get("LOCALKI_RUN_API_REGRESSION") == "1"


@unittest.skipUnless(RUN, "Setzen Sie LOCALKI_RUN_API_REGRESSION=1")
class TestRealTranscription(unittest.TestCase):
    """A1/A2: the four words the small tiers get wrong, and honest timestamps."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        wav = audio_fixtures.german_meeting_wav(Path(cls._tmp.name) / "besprechung.wav")
        if wav is None:
            raise unittest.SkipTest(
                "Piper-Stimme fehlt: backend/models/piper/de_DE-thorsten-medium.onnx"
            )
        try:
            asr_models.model_path()
        except asr_models.AsrModelMissingError as exc:
            raise unittest.SkipTest(str(exc))
        cls.transcript = audio_transcribe.transcribe_file(wav)
        cls.wav = wav

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_the_hard_german_words_survive(self):
        """A1. `tiny` produced 'der Aufrissverlingung' and 'Rausch mit' here."""
        text = self.transcript.text
        for word in ("Umsatzsteuervoranmeldung", "Dauerfristverlängerung",
                     "Frau Schmidt", "10. März"):
            self.assertIn(word, text, f"{word!r} fehlt in: {text!r}")

    def test_german_is_detected_not_assumed(self):
        self.assertEqual("de", self.transcript.language)
        self.assertGreater(self.transcript.language_probability, 0.9)

    def test_the_segments_cover_the_speech_in_order(self):
        """A2."""
        segments = self.transcript.segments
        self.assertGreaterEqual(len(segments), 3)
        for earlier, later in zip(segments, segments[1:]):
            self.assertLessEqual(earlier.end, later.start + 0.01)
        self.assertLess(segments[0].start, 1.0)
        self.assertGreater(segments[-1].end, self.transcript.duration * 0.8)

    def test_the_minutes_quote_the_real_recording(self):
        """A3: kind, quote and a timestamp inside the segment that said it."""
        items = audio_minutes.extract(self.transcript.segments)
        kinds = {item.kind for item in items}
        self.assertEqual({"ENTSCHEIDUNG", "FRIST", "AUFGABE"}, kinds)
        for item in items:
            self.assertTrue(audio_minutes.verify_item(item, self.transcript.segments))
        deadline = [i for i in items if i.kind == "FRIST"][0]
        self.assertIn("10. März", deadline.quote)
        task = [i for i in items if i.kind == "AUFGABE"][0]
        self.assertEqual("Frau Schmidt", task.owner)

    def test_the_spoken_amount_produces_no_item_and_no_fact(self):
        """A4, first half. Whisper writes '12.480' with full confidence."""
        self.assertIn("12.480", self.transcript.text)
        for item in audio_minutes.extract(self.transcript.segments):
            self.assertNotIn("12.480", item.quote)

    def test_the_amount_is_redacted_if_a_model_repeats_it(self):
        """A4, second half — the lint, over a genuinely transcribed figure."""
        from app.harness import compose
        from app.harness.facts import FactStore

        spoken = [s.text for s in self.transcript.segments if "12.480" in s.text][0]
        answer = compose.compose(f"In der Besprechung hiess es: {spoken}", FactStore())
        self.assertFalse(answer.clean)
        self.assertNotIn("12.480", "".join(s.get("text", "") for s in answer.segments))

    def test_re_ingest_replaces_and_stays_inside_one_mandant(self):
        """A6/A7, against a real transcript rather than a fixture."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "localki.sqlite3"
            from app.core import central_db

            central_db.run_migrations(db, app_build="test")
            with mock.patch.object(store, "db_path", return_value=db):
                items = audio_minutes.extract(self.transcript.segments)
                for _ in range(2):
                    store.save_document("muster-gmbh", "besprechung.wav", str(self.wav),
                                        self.transcript, items)
                self.assertEqual(len(self.transcript.segments),
                                 len(store.read_segments("muster-gmbh", "besprechung.wav")))
                self.assertEqual([], store.read_items("schmidt-gmbh", "besprechung.wav"))


@unittest.skipUnless(RUN, "Setzen Sie LOCALKI_RUN_API_REGRESSION=1")
class TestRealRefusals(unittest.TestCase):
    """A5: both refusals, in German, without a traceback reaching the user."""

    def test_silence_is_refused(self):
        import struct
        import wave

        try:
            asr_models.model_path()
        except asr_models.AsrModelMissingError as exc:
            raise unittest.SkipTest(str(exc))

        with tempfile.TemporaryDirectory() as tmp:
            silent = Path(tmp) / "stille.wav"
            with wave.open(str(silent), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(16000)
                handle.writeframes(struct.pack("<3200h", *([0] * 3200)))
            with self.assertRaises(audio_transcribe.AudioSilentError) as ctx:
                audio_transcribe.transcribe_file(silent)
        self.assertIn("keine Sprache", str(ctx.exception))

    def test_missing_weights_name_the_fetch_script(self):
        with self.assertRaises(asr_models.AsrModelMissingError) as ctx:
            asr_models.model_path(base_dir=Path("Z:/gibt-es-nicht"))
        self.assertIn("fetch_asr_model.py", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
