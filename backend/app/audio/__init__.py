"""Audio intake: a recording becomes timestamped speech, and speech becomes
minutes that quote it (PROJECT.md §5b 5.4).

The one thing this package deliberately does NOT do is produce a figure. See
``minutes.py`` and spec 5.4 D3.
"""

from app.audio.minutes import MinuteItem, extract, verify_item
from app.audio.models import AsrModelMissingError, describe, load_model, reset_cache
from app.audio.transcribe import (
    AudioSilentError,
    AudioUnreadableError,
    Segment,
    Transcript,
    transcribe_file,
)

__all__ = [
    "AsrModelMissingError",
    "AudioSilentError",
    "AudioUnreadableError",
    "MinuteItem",
    "Segment",
    "Transcript",
    "describe",
    "extract",
    "load_model",
    "reset_cache",
    "transcribe_file",
    "verify_item",
]
