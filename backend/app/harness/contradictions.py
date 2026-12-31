"""BUG-F05: the same position, two different values, one silently chosen.

The user's document carries ``Vorauszahlungen`` twice — a placeholder zero on one
tab, and three quarterly payments in an SAP account listing. The app retrieved
the zero and stopped. Rule 9 of the harness system prompt already tells the
model to name every occurrence and never pick one quietly, but on the shipping
path nothing DETECTED the conflict, so rule 9 had nothing to fire on.
``rag_agent._find_contradictions`` did this for the ``?dev=1`` shell — the
surface the user never opens.

Three deliberate differences from that dev-shell version, each of which was a
defect there:

1. **Every occurrence is kept.** It reported the first two distinct values.
   "Never silently pick one" is the entire requirement, and showing two of
   four is still picking, just less obviously.
2. **Values compare as numbers, not as strings.** ``104.250`` and
   ``104.250,00`` are one figure. Reporting those two as a conflict teaches
   the user that the warning is noise, which costs more than the feature is worth.
3. **The label is the whole line prefix.** Its regex captured the single word
   in front of the number, which turns ``Steuerrueckstellungen gesamt`` into
   ``gesamt`` — dropping precisely the word that distinguishes BUG-F01's two
   provisions from each other.

This module registers no fact and asserts nothing. It names what it found and
where, and leaves the choice with the user — a conflict this cannot resolve is not
a conflict it may resolve by ranking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from core.query_rewriter import fold_tokens

# A label is a caption, not a sentence. Both ceilings exist because a line of
# prose that happens to end in a figure otherwise becomes a "label", and two
# such lines differing only in the figure read as a contradiction.
_MAX_LABEL_CHARS = 60
_MAX_LABEL_WORDS = 5

# The block rides in the tool result, inside a 8192-token window whose system
# prompt already spends 2634. Unbounded, it truncates the question rather than
# itself — the guard in ollama_guard would refuse the turn outright.
_MAX_GROUPS = 4
_MAX_OCCURRENCES = 5

_NUMBER_RE = re.compile(r"\d[\d.,]*\d|\d")
_UNIT_RE = re.compile(r"^\s*(EUR|€|TEUR|T€|%)")
_YEAR_RE = re.compile(r"^\d{4}$")
_LABEL_STRIP = " \t:.…-–—|*•·"
_HAS_LETTER_RE = re.compile(r"[^\W\d_]", re.UNICODE)


@dataclass(frozen=True)
class Occurrence:
    """One reading, exactly as the document writes it."""
    label: str
    value_text: str
    filename: str
    page_number: int


@dataclass(frozen=True)
class Contradiction:
    label: str
    occurrences: tuple[Occurrence, ...]


def _read_number(raw: str) -> Decimal | None:
    """Read a German figure. ``48.000`` is fifty-eight thousand; ``1.5`` is not.

    The separator is genuinely ambiguous in this corpus: SAP exports write a
    decimal point inside otherwise German documents (that seam is BUG-F03).
    A dot is read as a thousands separator only when every group behind it is
    exactly three digits, which is what a thousands separator always produces.
    """
    raw = raw.strip()
    if not raw:
        return None
    try:
        if "," in raw:
            # Comma decides: it is the decimal separator, dots group thousands.
            return Decimal(raw.replace(".", "").replace(",", "."))
        if "." in raw:
            head, *rest = raw.split(".")
            if head and len(head) <= 3 and rest and all(len(part) == 3 for part in rest):
                return Decimal(raw.replace(".", ""))
            return Decimal(raw)
        return Decimal(raw)
    except InvalidOperation:
        return None


def _clean_label(raw: str) -> str:
    label = raw.strip().strip(_LABEL_STRIP).strip()
    if not label or not _HAS_LETTER_RE.search(label):
        return ""
    if len(label) > _MAX_LABEL_CHARS or len(label.split()) > _MAX_LABEL_WORDS:
        return ""
    return label


def _is_year(raw: str) -> bool:
    return bool(_YEAR_RE.match(raw)) and 1900 <= int(raw) <= 2100


def _scan_line(line: str) -> tuple[str, str, Decimal] | None:
    """One label and one value, or nothing.

    A line carrying two or more figures is table data — ``Musterstadt 400 60,00``
    has no single value belonging to its row header, and pairing the header
    with each figure in turn invents readings that were never written. Skipping
    is a miss; pairing is a false alarm, and a warning the user learns to ignore is
    worse than one that stays quiet.

    The one exception is a year standing IN FRONT of the figure:
    ``Vorauszahlungen 2024 104.250`` is an ordinary balance-sheet line, and a
    year is never the value of a money caption. A year in the value position is
    left alone — there it really is the value.
    """
    text = line.replace("|", " ")
    matches = list(_NUMBER_RE.finditer(text))
    if not matches:
        return None
    match = matches[-1]
    if any(not _is_year(m.group(0)) for m in matches[:-1]):
        return None

    value = _read_number(match.group(0))
    if value is None:
        return None

    label = _clean_label(text[: match.start()])
    if not label:
        return None

    unit = _UNIT_RE.match(text[match.end():])
    value_text = match.group(0) + (" " + unit.group(1) if unit else "")
    return label, value_text, value


def find_contradictions(hits: list[dict]) -> list[Contradiction]:
    """Labels that carry more than one distinct figure across the passages."""
    groups: dict[str, list[tuple[Occurrence, Decimal]]] = {}
    order: dict[str, int] = {}

    for hit in hits:
        filename = hit.get("filename") or "?"
        page = int(hit.get("page_number", -1) or -1)
        for line in (hit.get("text") or "").splitlines():
            scanned = _scan_line(line)
            if scanned is None:
                continue
            label, value_text, value = scanned
            key = " ".join(fold_tokens(label))
            if not key:
                continue
            order.setdefault(key, len(order))
            groups.setdefault(key, []).append(
                (Occurrence(label, value_text, filename, page), value)
            )

    found: list[Contradiction] = []
    for key, entries in groups.items():
        if len({value for _, value in entries} ) < 2:
            continue
        seen: set[tuple[str, str, int]] = set()
        occurrences: list[Occurrence] = []
        for occurrence, _ in entries:
            fingerprint = (occurrence.value_text, occurrence.filename, occurrence.page_number)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            occurrences.append(occurrence)
        found.append(Contradiction(occurrences[0].label, tuple(occurrences)))

    found.sort(key=lambda c: (-len(c.occurrences), order[" ".join(fold_tokens(c.label))]))
    return found


def _source(occurrence: Occurrence) -> str:
    if occurrence.page_number > 0:
        return f"{occurrence.filename}, Seite {occurrence.page_number}"
    return occurrence.filename


def format_contradictions(found: list[Contradiction]) -> str:
    """Deterministic German text. Never model output, never a ranking."""
    if not found:
        return ""

    lines = [
        "ACHTUNG — dieselbe Position steht in den Fundstellen mit verschiedenen "
        "Werten. Nennen Sie nach Regel 9 ALLE Vorkommen mit ihrer Quelle und "
        "waehlen Sie keines davon aus:"
    ]
    for contradiction in found[:_MAX_GROUPS]:
        shown = contradiction.occurrences[:_MAX_OCCURRENCES]
        rest = len(contradiction.occurrences) - len(shown)
        entries = "; ".join(f"{o.value_text} ({_source(o)})" for o in shown)
        if rest > 0:
            entries += f"; {rest} weitere Fundstelle(n)"
        lines.append(f"- {contradiction.label}: {entries}")

    hidden = len(found) - min(len(found), _MAX_GROUPS)
    if hidden > 0:
        lines.append(f"- {hidden} weitere Position(en) mit abweichenden Werten.")
    return "\n".join(lines)
