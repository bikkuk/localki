"""Minutes: what fires, what deliberately does not, and what gets dropped."""
import unittest

from app.audio import minutes as audio_minutes
from app.audio.minutes import MinuteItem
from app.audio.transcribe import Segment
from app.core.config import settings
from engines.spreadsheet.tests.audio_fixtures import fake_transcript


def _kinds(items) -> set[str]:
    return {item.kind for item in items}


def _of_kind(items, kind):
    return [item for item in items if item.kind == kind]


class TestMinuteExtraction(unittest.TestCase):
    def setUp(self):
        self.transcript = fake_transcript()
        self.items = audio_minutes.extract(self.transcript.segments)

    def test_the_three_kinds_are_each_found_once(self):
        self.assertEqual({"ENTSCHEIDUNG", "FRIST", "AUFGABE"}, _kinds(self.items))

    def test_the_decision_quotes_the_recording_verbatim(self):
        decision = _of_kind(self.items, "ENTSCHEIDUNG")[0]
        self.assertIn("Dauerfristverlängerung", decision.quote)
        self.assertIn(decision.quote, self.transcript.segments[decision.seq].text)

    def test_the_action_item_carries_its_owner(self):
        task = _of_kind(self.items, "AUFGABE")[0]
        self.assertEqual("Frau Schmidt", task.owner)

    def test_the_deadline_is_the_sentence_with_the_date(self):
        deadline = _of_kind(self.items, "FRIST")[0]
        self.assertIn("10. März", deadline.quote)

    def test_every_item_points_inside_its_own_segment(self):
        for item in self.items:
            segment = self.transcript.segments[item.seq]
            self.assertTrue(segment.contains(item.start, item.end))

    def test_the_money_sentence_produces_no_item_at_all(self):
        """D3. Nothing in this package may turn a spoken figure into anything."""
        for item in self.items:
            self.assertNotIn("12.480", item.quote)

    def test_a_timestamp_is_rendered_for_the_user_to_find(self):
        self.assertRegex(self.items[0].timestamp_de, r"^\d\d:\d\d$")


class TestWhatMustNotFire(unittest.TestCase):
    def test_a_deadline_marker_without_a_date_is_not_a_deadline(self):
        segments = (Segment(0, 0.0, 3.0, "Die Frist ist wirklich sehr knapp."),)
        self.assertEqual([], _of_kind(audio_minutes.extract(segments), "FRIST"))

    def test_a_date_without_a_marker_is_not_a_deadline(self):
        segments = (Segment(0, 0.0, 3.0, "Wir sprachen am 10. März darüber."),)
        self.assertEqual([], _of_kind(audio_minutes.extract(segments), "FRIST"))

    def test_geprueft_does_not_fire_the_pruef_task_rule(self):
        """Word boundaries, not substrings: 'geprüft' is a report, not a task."""
        segments = (Segment(0, 0.0, 3.0, "Wir haben die Voranmeldung geprüft."),)
        self.assertEqual([], _of_kind(audio_minutes.extract(segments), "AUFGABE"))

    def test_a_low_confidence_segment_yields_nothing(self):
        segments = (
            Segment(0, 0.0, 3.0, "Wir entscheiden, den Antrag zu stellen.",
                    avg_logprob=-3.0),
        )
        self.assertLess(segments[0].confidence, settings.asr_min_segment_confidence)
        self.assertEqual([], audio_minutes.extract(segments))


class TestTheVerificationGate(unittest.TestCase):
    """The gate is the whole trust model: no quote, no item."""

    def setUp(self):
        self.segments = fake_transcript().segments

    def test_a_fabricated_quote_is_rejected(self):
        forged = MinuteItem("ENTSCHEIDUNG", "Wir entscheiden, alles zu genehmigen.",
                            0.0, 3.2, 0)
        self.assertFalse(audio_minutes.verify_item(forged, self.segments))

    def test_a_real_quote_against_the_wrong_segment_is_rejected(self):
        real = self.segments[1].text
        misfiled = MinuteItem("ENTSCHEIDUNG", real, 0.0, 3.2, 0)
        self.assertFalse(audio_minutes.verify_item(misfiled, self.segments))

    def test_a_timestamp_outside_its_segment_is_rejected(self):
        drifted = MinuteItem("ENTSCHEIDUNG", self.segments[1].text, 0.0, 99.0, 1)
        self.assertFalse(audio_minutes.verify_item(drifted, self.segments))

    def test_an_honest_item_survives(self):
        honest = MinuteItem("ENTSCHEIDUNG", self.segments[1].text,
                            self.segments[1].start, self.segments[1].end, 1)
        self.assertTrue(audio_minutes.verify_item(honest, self.segments))


if __name__ == "__main__":
    unittest.main()
