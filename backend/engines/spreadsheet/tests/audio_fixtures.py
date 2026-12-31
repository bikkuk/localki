"""German audio and German transcripts, both generated — never a real recording.

No assistant may open the user's files, and none of her recordings may be
committed, so the acceptance fixture is *synthesised*. This machine has no
German TTS voice (SAPI offers only en-US David and Zira, checked
2026-07-31), so Piper supplies one. Same principle as 5.3's in-test
generated invoices.

``GROUND_TRUTH`` is the single source both halves read: the WAV is spoken
from it and the fake transcript is built from it, so the unit tests and the
acceptance test can never drift apart.
"""

from __future__ import annotations

import os
import wave
from pathlib import Path

from app.audio.transcribe import Segment, Transcript

# One decision, one action item with an owner, one deadline, and one spoken
# money figure — the four things 5.4 must handle plus the one it must refuse.
GROUND_TRUTH: tuple[str, ...] = (
    "Guten Morgen. Wir haben die Umsatzsteuervoranmeldung für die Muster GmbH geprüft.",
    "Wir entscheiden, den Antrag auf Dauerfristverlängerung zu stellen.",
    "Frau Schmidt übernimmt die Vorbereitung der Unterlagen.",
    "Die Abgabe muss bis zum 10. März erfolgen.",
    "Der offene Betrag beträgt 12.480 Euro.",
)

# What Piper is asked to say. Umlauts are spelled out because the ONNX voice
# is fed plain text and the transliteration is what it pronounces correctly.
SPOKEN_TEXT = (
    "Guten Morgen. Wir haben die Umsatzsteuervoranmeldung fuer die Muster GmbH geprueft. "
    "Wir entscheiden, den Antrag auf Dauerfristverlaengerung zu stellen. "
    "Frau Schmidt uebernimmt die Vorbereitung der Unterlagen. "
    "Die Abgabe muss bis zum zehnten Maerz erfolgen. "
    "Der offene Betrag betraegt zwoelftausendvierhundertachtzig Euro."
)

PIPER_VOICE = "de_DE-thorsten-medium"

# A good decode: exp(-0.055) = 0.946. faster-whisper reports ONE avg_logprob
# per decode window, so a real transcript really does repeat the value.
GOOD_LOGPROB = -0.055


def fake_transcript(logprob: float = GOOD_LOGPROB) -> Transcript:
    """The ground truth as a Transcript, with plausible 3-second segments."""
    segments = tuple(
        Segment(
            seq=index,
            start=round(index * 3.5, 3),
            end=round(index * 3.5 + 3.2, 3),
            text=text,
            avg_logprob=logprob,
            no_speech_prob=0.002,
        )
        for index, text in enumerate(GROUND_TRUTH)
    )
    return Transcript(
        language="de",
        language_probability=1.0,
        duration=round(len(GROUND_TRUTH) * 3.5, 3),
        model_name="fixture",
        segments=segments,
    )


class FakeWhisperModel:
    """Stands in for faster_whisper.WhisperModel so no test loads 3 GB."""

    class _Info:
        def __init__(self, language: str, duration: float):
            self.language = language
            self.language_probability = 1.0
            self.duration = duration

    def __init__(self, transcript: Transcript | None = None):
        self.transcript = transcript or fake_transcript()
        self.calls: list[dict] = []

    def transcribe(self, path, **kwargs):
        self.calls.append({"path": path, **kwargs})
        language = kwargs.get("language") or self.transcript.language
        return (
            iter(self.transcript.segments),
            self._Info(language, self.transcript.duration),
        )


def piper_voice_path() -> Path | None:
    """The Piper voice, if it has been fetched. ``RAG_PIPER_VOICE_DIR`` overrides."""
    override = os.environ.get("RAG_PIPER_VOICE_DIR")
    candidates = [Path(override)] if override else []
    from app.core.config import settings

    candidates.append(Path(settings.asr_model_dir).parent / "piper")
    for directory in candidates:
        onnx = directory / f"{PIPER_VOICE}.onnx"
        if onnx.is_file() and (directory / f"{PIPER_VOICE}.onnx.json").is_file():
            return onnx
    return None


def german_meeting_wav(destination: Path) -> Path | None:
    """Speak GROUND_TRUTH into a WAV. ``None`` when Piper or the voice is absent."""
    if destination.is_file() and destination.stat().st_size > 0:
        return destination
    voice_path = piper_voice_path()
    if voice_path is None:
        return None
    try:
        from piper import PiperVoice
    except ImportError:
        return None

    from piper import SynthesisConfig

    # ⚠ Piper's VITS voice is STOCHASTIC by default: the same text synthesised
    # twice is not the same audio, and two runs of this fixture disagreed on
    # whether Whisper heard "Frau Schmidt" or "Rausch mit". A fixture that
    # varies makes an acceptance suite look flaky, and this project has
    # already lost a session to a red run being explained away as noise
    # (PROJECT.md §6.24). Zeroing both noise scales makes it reproducible.
    steady = SynthesisConfig(noise_scale=0.0, noise_w_scale=0.0, length_scale=1.0)

    destination.parent.mkdir(parents=True, exist_ok=True)
    voice = PiperVoice.load(str(voice_path))
    with wave.open(str(destination), "wb") as handle:
        voice.synthesize_wav(SPOKEN_TEXT, handle, syn_config=steady)
    return destination
