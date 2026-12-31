"""Two granularities out of one retrieval: the line to quote, and its context.

A chunk is a region, not a citation. Retrieval hands the model up to 1200
characters and nothing says which sentence carried the claim, so a correct
chunk still produces a quote that drifts a paragraph away from its evidence.

Scoring is deliberate and dull — how many of the question's content words the
line contains, normalised so a long line cannot win by sheer surface area. No
second embedding call, no model call: picking which line to show must not
become another thing that can be wrong in an interesting way.
"""

from __future__ import annotations

import re

from core.ai_core.memory.service import KnowledgeService

# One line is usually the claim; two covers a condition stated in the next
# sentence ("...bis zum 10. / bei Dauerfristverlaengerung..."). More than that
# and we are back to handing over a region.
DEFAULT_MAX_LINES = 2

# A line has to do better than share one incidental word.
_MIN_SCORE = 0.34

# German breaks a naive sentence splitter in three ways that occur constantly
# in tax documents.
#
# Two of them — ordinals ("bis zum 10. des Folgemonats") and abbreviations
# ("§ 15 Abs. 1 UStG") — are followed by a LOWERCASE word, while a real German
# sentence always starts capitalised, so requiring a capital after the period
# handles both. A digit-lookbehind was tried first and was worse: it also
# refused to split "…Bescheid 2025. Die Vorsteuer…".
#
# The third was found on 2026-07-31 while building 5.4 and the capital rule
# gets it WRONG: **a German month name is capitalised**, so "bis zum 10. März"
# split into "…bis zum 10." and "März erfolgen." — a date cut in half, and a
# deadline is the one thing in this corpus that must not be. Dates in this
# shape are everywhere ("zum 31. Dezember", "ab 1. Januar"). So a period
# preceded by a digit splits only when a month name does NOT follow.
_MONTHS = (
    "Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember"
)
_SPLIT_RE = re.compile(
    r"[\n\r]+"
    rf"|(?<=\d\.)\s+(?=[A-ZÄÖÜ])(?!(?:{_MONTHS})\b)"
    r"|(?<=[.!?:;])(?<!\d\.)\s+(?=[A-ZÄÖÜ])"
)
_WORD_RE = re.compile(r"[0-9A-Za-zÄÖÜäöüß§]+")


def split_sentences(text: str) -> list[str]:
    """German-safe sentence split. See ``_SPLIT_RE`` for why the rule is that.

    Public because 5.4's minutes extraction needs the identical rule over
    transcript segments, and a hard-won regex that exists twice drifts.
    """
    return [part.strip() for part in _SPLIT_RE.split(text or "") if part.strip()]


def _terms(text: str) -> set[str]:
    return {
        word for word in _WORD_RE.findall((text or "").lower())
        if len(word) >= 3 and word not in KnowledgeService._STOPWORDS
    }


def best_lines(chunk: str, query: str, max_lines: int = DEFAULT_MAX_LINES) -> list[str]:
    """The lines of ``chunk`` that actually answer ``query``, best first."""
    wanted = _terms(query)
    if not wanted or not (chunk or "").strip():
        return []

    scored: list[tuple[float, int, str]] = []
    for index, raw in enumerate(_SPLIT_RE.split(chunk)):
        line = raw.strip()
        if len(line) < 12:
            continue
        present = _terms(line)
        if not present:
            continue
        overlap = len(wanted & present)
        if not overlap:
            continue
        # Normalise by the query, not the line: a line that covers more of the
        # question wins, and a long paragraph gains nothing from its length.
        scored.append((overlap / len(wanted), index, line))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [line for score, _, line in scored[:max_lines] if score >= _MIN_SCORE]
