"""Decisions, deadlines and action items — each one quoting the recording.

Two rules govern this file, and both are inherited rather than invented.

**No model call.** 5.2 D6 forbids one at intake, and this runs at intake.
Every item here comes from a German cue rule that a test can pin, which is
also what keeps the phase debuggable in a language the model would otherwise
be paraphrasing.

**Nothing may be asserted that is not quoted.** Every item carries a verbatim
substring of a real segment and that segment's timestamps, and
``verify_item`` drops anything that does not. This is 5.1's composer contract
in a modality where the evidence is a sound rather than a cell — the quote and
the timestamp are the only provenance an audio claim can have, so an item
without them is not weak evidence, it is no evidence.

⚠ **A figure heard in a recording is never a fact** (spec D3). There is no
``register_fact`` in this package and there must never be one: Whisper turns
*zwoelftausendvierhundertachtzig* into a clean, confident "12.480", and the
neighbouring word *achtundachtzig* renders just as cleanly. 5.1's money lint
redacts any digit the model did not get from the fact store, so refusing to
build a producer here is the entire enforcement.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.audio.transcribe import Segment
from app.core.config import settings
from app.harness.passages import split_sentences

MinuteKind = str  # "ENTSCHEIDUNG" | "FRIST" | "AUFGABE"

KIND_LABELS_DE = {
    "ENTSCHEIDUNG": "Entscheidung",
    "FRIST": "Frist",
    "AUFGABE": "Aufgabe",
}

_DECISION_RULES = (
    ("wir_entscheiden", re.compile(r"\bwir\s+entscheiden\b", re.I)),
    ("wir_haben_entschieden", re.compile(r"\bwir\s+haben\s+(?:uns\s+)?entschieden\b", re.I)),
    ("beschlossen", re.compile(r"\bbeschlossen\b", re.I)),
    ("einigen_uns", re.compile(r"\bwir\s+einigen\s+uns\b", re.I)),
    ("festgelegt", re.compile(r"\b(?:festgelegt|legen\s+wir\s+fest)\b", re.I)),
    ("entscheidung", re.compile(r"\bEntscheidung\b")),
)

_TASK_RULES = (
    ("uebernimmt", re.compile(r"\büberni(?:mmt|hmt)\b", re.I)),
    ("kuemmert_sich", re.compile(r"\bkümmert\s+sich\b", re.I)),
    ("bereitet_vor", re.compile(r"\bbereitet\b.*\bvor\b", re.I)),
    ("erstellt", re.compile(r"\berstellt\b", re.I)),
    ("prueft", re.compile(r"\bprüft\b", re.I)),
    ("bitte", re.compile(r"\bbitte\b", re.I)),
    ("soll", re.compile(r"\bsoll(?:en|st)?\b", re.I)),
)

# A deadline needs BOTH a marker and something date-shaped. "Die Frist ist
# knapp" is not a deadline, and inventing a date for it would be exactly the
# failure 5.8 names.
_DEADLINE_MARKERS = re.compile(
    r"\b(?:bis\s+zum|bis\s+spätestens|spätestens|Frist|fällig|Abgabe|Termin|"
    r"einzureichen|abzugeben)\b",
    re.I,
)
_MONTHS = (
    "Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember"
)
_DATE_SHAPES = (
    re.compile(rf"\b\d{{1,2}}\.\s?(?:{_MONTHS})\b", re.I),
    re.compile(r"\b\d{1,2}\.\d{1,2}\.(?:\d{2,4})?\b"),
    re.compile(r"\b(?:zum|am)\s+\d{1,2}\.", re.I),
    re.compile(r"\b(?:morgen|übermorgen|Monatsende|Quartalsende|Jahresende)\b", re.I),
    re.compile(r"\b(?:nächste[nrs]?|kommende[nrs]?)\s+(?:Woche|Monat|Quartal|Jahr)\b", re.I),
)

# "Frau Schmidt uebernimmt ..." and "Schmidt uebernimmt ...". Deliberately
# narrow: a wrong owner on an action item is worse than none.
_OWNER_TITLE = re.compile(r"\b(Frau|Herr)\s+([A-ZÄÖÜ][a-zäöüß]+(?:\s+[A-ZÄÖÜ][a-zäöüß]+)?)")
_OWNER_BEFORE_VERB = re.compile(
    r"\b([A-ZÄÖÜ][a-zäöüß]{2,})\s+(?:übernimmt|kümmert|erstellt|prüft|bereitet)"
)


@dataclass(frozen=True)
class MinuteItem:
    kind: MinuteKind
    quote: str
    start: float
    end: float
    seq: int
    owner: str = ""
    rule: str = ""

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "label_de": KIND_LABELS_DE.get(self.kind, self.kind),
            "quote": self.quote,
            "start": self.start,
            "end": self.end,
            "seq": self.seq,
            "owner": self.owner,
            "rule": self.rule,
        }

    @property
    def timestamp_de(self) -> str:
        return f"{int(self.start // 60):02d}:{int(self.start % 60):02d}"


def _matched_rule(sentence: str, rules) -> str:
    for name, pattern in rules:
        if pattern.search(sentence):
            return name
    return ""


def _is_deadline(sentence: str) -> str:
    if not _DEADLINE_MARKERS.search(sentence):
        return ""
    for shape in _DATE_SHAPES:
        if shape.search(sentence):
            return "frist_marker_und_datum"
    return ""


def find_owner(sentence: str) -> str:
    match = _OWNER_TITLE.search(sentence)
    if match:
        return f"{match.group(1)} {match.group(2)}"
    match = _OWNER_BEFORE_VERB.search(sentence)
    if match:
        return match.group(1)
    return ""


def verify_item(item: MinuteItem, segments) -> bool:
    """The gate. An item survives only if the recording really says it.

    Kept as a named function rather than an inline ``if`` so that any later
    producer — including a model that rephrases — has to pass through the
    same check to get an item into the store.
    """
    by_seq = {segment.seq: segment for segment in segments}
    segment = by_seq.get(item.seq)
    if segment is None or not item.quote:
        return False
    if item.quote not in segment.text:
        return False
    return segment.contains(item.start, item.end)


def extract(segments) -> list[MinuteItem]:
    """Every minute item the recording actually contains, in spoken order."""
    floor = float(settings.asr_min_segment_confidence)
    items: list[MinuteItem] = []

    for segment in segments:
        if segment.confidence < floor:
            # Still indexed as text; simply not quotable back at the user.
            continue
        for sentence in split_sentences(segment.text) or [segment.text]:
            if len(sentence) < 8:
                continue
            owner = find_owner(sentence)
            for kind, rule in (
                ("ENTSCHEIDUNG", _matched_rule(sentence, _DECISION_RULES)),
                ("FRIST", _is_deadline(sentence)),
                ("AUFGABE", _matched_rule(sentence, _TASK_RULES)),
            ):
                if not rule:
                    continue
                item = MinuteItem(
                    kind=kind,
                    quote=sentence,
                    start=segment.start,
                    end=segment.end,
                    seq=segment.seq,
                    owner=owner if kind == "AUFGABE" else "",
                    rule=rule,
                )
                if verify_item(item, segments):
                    items.append(item)

    return items
