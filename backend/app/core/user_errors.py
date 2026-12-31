"""One boundary between engine internals and what the user reads.

Fixed here rather than in ``get_db_connection`` deliberately: the absolute
path is wanted in the log, where it is how a defect gets diagnosed. It is
not wanted on the screen of a Steuerberaterin, where it reads as the app
being broken.

A message that is already clean German passes through untouched — the point
is to remove leaks, not to flatten every useful sentence into a generic one.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# C:\... or \\server\share\...
_WINDOWS_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"']*|\\\\[^\s\"']+")
# /a/b — the lookbehind keeps German "Blatt/Blätter" and "(.xlsx/.xls)" out.
_POSIX_PATH_RE = re.compile(r"(?<![\w.])/(?:[\w.\-]+/)+[\w.\-]*")

_INTERNAL_MARKERS = (".sqlite3", ".db-wal", "chroma.sqlite3", "traceback")

_KNOWN: tuple[tuple[str, str], ...] = (
    ("datenbank nicht gefunden",
     "Für diesen Mandanten ist noch keine Arbeitsmappe eingelesen."),
    ("no such table",
     "Für diese Arbeitsmappe liegen noch keine eingelesenen Daten vor."),
    ("permission denied",
     "Die Datei ist noch geöffnet oder gesperrt. Bitte schließen Sie sie und "
     "versuchen Sie es erneut."),
    ("being used by another process",
     "Die Datei ist noch geöffnet oder gesperrt. Bitte schließen Sie sie und "
     "versuchen Sie es erneut."),
)

_GENERIC = ("Der Vorgang ist fehlgeschlagen. Die Einzelheiten stehen im Protokoll "
            "dieses Rechners.")


def user_safe(raw: object, *, context: str = "") -> str:
    """Return a version of ``raw`` that is safe to show the user. Logs the original."""
    text = str(raw or "").strip()
    if not text:
        return ""

    logger.warning("Sichtbarer Fehler%s: %s",
                   f" ({context})" if context else "", text)

    lowered = text.lower()
    for needle, message in _KNOWN:
        if needle in lowered:
            return message

    leaks = (_WINDOWS_PATH_RE.search(text)
             or _POSIX_PATH_RE.search(text)
             or any(marker in lowered for marker in _INTERNAL_MARKERS))
    return _GENERIC if leaks else text
