"""Transcription: timestamps, a real language, and a refusal instead of silence."""
import tempfile
import unittest
from pathlib import Path

from app.audio import transcribe as audio_transcribe
from app.audio.transcribe import AudioSilentError, AudioUnreadableError, Segment
from app.core.config import settings
from engines.spreadsheet.tests.audio_fixtures import FakeWhisperModel, fake_transcript


def _touch_audio() -> Path:
    handle = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    handle.write(b"RIFF....WAVE")
    handle.close()
    return Path(handle.name)


class TestTranscribe(unittest.TestCase):
    def setUp(self):
        self.path = _touch_audio()
        self.addCleanup(lambda: self.path.unlink(missing_ok=True))

    def test_every_segment_carries_a_start_and_an_end(self):
        result = audio_transcribe.transcribe_file(self.path, model=FakeWhisperModel())
        self.assertEqual(5, len(result.segments))
        for segment in result.segments:
            self.assertLess(segment.start, segment.end)
        starts = [s.start for s in result.segments]
        self.assertEqual(sorted(starts), starts)

    def test_the_detected_language_is_recorded_not_the_german_prior(self):
        english = fake_transcript()
        object.__setattr__(english, "language", "en")
        result = audio_transcribe.transcribe_file(self.path, model=FakeWhisperModel(english))
        self.assertEqual("en", result.language)
        self.assertFalse(result.is_german)

    def test_no_language_is_forced_when_the_setting_is_empty(self):
        """D7: the hardcoded language='de' was one of the four stub defects."""
        model = FakeWhisperModel()
        original = settings.asr_language
        settings.asr_language = ""
        try:
            audio_transcribe.transcribe_file(self.path, model=model)
        finally:
            settings.asr_language = original
        self.assertIsNone(model.calls[0]["language"])

    def test_silence_refuses_in_german_rather_than_succeeding_empty(self):
        empty = fake_transcript()
        object.__setattr__(empty, "segments", ())
        with self.assertRaises(AudioSilentError) as ctx:
            audio_transcribe.transcribe_file(self.path, model=FakeWhisperModel(empty))
        self.assertIn("keine Sprache", str(ctx.exception))

    def test_a_missing_file_refuses_in_german(self):
        with self.assertRaises(AudioUnreadableError) as ctx:
            audio_transcribe.transcribe_file(Path("Z:/gibt-es-nicht.mp3"))
        self.assertIn("nicht gefunden", str(ctx.exception))

    def test_a_decoder_failure_becomes_a_german_refusal(self):
        class Broken:
            def transcribe(self, *args, **kwargs):
                raise RuntimeError("Invalid data found when processing input")

        with self.assertRaises(AudioUnreadableError) as ctx:
            audio_transcribe.transcribe_file(self.path, model=Broken())
        self.assertNotIn("Invalid data", str(ctx.exception))

    def test_confidence_maps_logprob_monotonically_into_zero_to_one(self):
        table = [(-0.055, 0.94, 0.95), (-1.0, 0.36, 0.37), (-6.0, 0.0, 0.01)]
        for logprob, low, high in table:
            value = Segment(0, 0.0, 1.0, "x", avg_logprob=logprob).confidence
            self.assertGreaterEqual(value, low)
            self.assertLessEqual(value, high)
        self.assertEqual(1.0, Segment(0, 0.0, 1.0, "x", avg_logprob=5.0).confidence)

    def test_the_text_for_the_index_is_the_segments_joined(self):
        result = audio_transcribe.transcribe_file(self.path, model=FakeWhisperModel())
        self.assertIn("Dauerfristverlängerung", result.text)
        self.assertEqual(5, len(result.text.splitlines()))


if __name__ == "__main__":
    unittest.main()
