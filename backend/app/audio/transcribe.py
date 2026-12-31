"""A recording becomes timestamped speech. Nothing here produces a figure.

The unit that matters downstream is the ``Segment``: a stretch of speech with
a start, an end and a confidence. Every minute item (``minutes.py``) must
point at one, and the point of the timestamp is that the user can play the audio
and hear it for herself. That is the whole provenance model for this
modality — there is no glyph and no cell to cite.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)


class AudioSilentError(ValueError):
    """No speech in the file. A refusal, not an empty success."""


class AudioUnreadableError(ValueError):
    """The file could not be decoded at all."""


def _confidence(avg_logprob: float) -> float:
    """Whisper's mean token log-probability as a 0..1 number.

    ⚠ Measured 2026-07-31: faster-whisper reports **one avg_logprob per
    decode window**, not per segment — five consecutive segments of the
    fixture all came back at exactly -0.055. So this is a confidence in the
    passage, not in the individual sentence. It is used as a floor, never as
    a ranking between neighbouring segments, and nothing may present it as
    per-sentence certainty.
    """
    try:
        value = math.exp(float(avg_logprob))
    except (OverflowError, ValueError, TypeError):
        return 0.0
    return max(0.0, min(1.0, value))


@dataclass(frozen=True)
class Segment:
    seq: int
    start: float
    end: float
    text: str
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0

    @property
    def confidence(self) -> float:
        return _confidence(self.avg_logprob)

    def contains(self, start: float, end: float) -> bool:
        # A hundredth of a second of slack: the store round-trips floats.
        return self.start - 0.01 <= start and end <= self.end + 0.01


@dataclass(frozen=True)
class Transcript:
    language: str
    language_probability: float
    duration: float
    model_name: str
    segments: tuple[Segment, ...]

    @property
    def text(self) -> str:
        return "\n".join(s.text for s in self.segments if s.text)

    @property
    def is_german(self) -> bool:
        return self.language.lower().startswith("de")


def transcribe_file(path: Path | str, model=None, model_name: str = "") -> Transcript:
    """Read one audio file. Raises in German; never returns an empty success."""
    source = Path(path)
    if not source.is_file():
        raise AudioUnreadableError(
            f"Die Audiodatei {source.name} wurde nicht gefunden."
        )

    name = model_name or settings.asr_model_name
    if model is None:
        from app.audio import models as asr_models

        model = asr_models.load_model(name)

    language = settings.asr_language.strip() or None   # "" = detect (D7)
    try:
        raw_segments, info = model.transcribe(
            str(source),
            language=language,
            beam_size=int(settings.asr_beam_size),
            vad_filter=True,
        )
        collected = list(raw_segments)   # faster-whisper decodes lazily
    except Exception as exc:
        logger.exception("Transkription fehlgeschlagen (%s)", source.name)
        raise AudioUnreadableError(
            f"Die Audiodatei {source.name} konnte nicht gelesen werden."
        ) from exc

    segments = tuple(
        Segment(
            seq=index,
            start=round(float(getattr(item, "start", 0.0)), 3),
            end=round(float(getattr(item, "end", 0.0)), 3),
            text=str(getattr(item, "text", "")).strip(),
            avg_logprob=float(getattr(item, "avg_logprob", 0.0) or 0.0),
            no_speech_prob=float(getattr(item, "no_speech_prob", 0.0) or 0.0),
        )
        for index, item in enumerate(collected)
    )
    segments = tuple(s for s in segments if s.text)

    if not segments:
        raise AudioSilentError(
            f"In der Aufnahme {source.name} wurde keine Sprache gefunden."
        )

    return Transcript(
        language=str(getattr(info, "language", "") or ""),
        language_probability=float(getattr(info, "language_probability", 0.0) or 0.0),
        duration=float(getattr(info, "duration", 0.0) or 0.0),
        model_name=name,
        segments=segments,
    )
