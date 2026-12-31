"""Substitute engine values into the model's text, and refuse bare digits.

The model emits ``⟦F1⟧``. This module replaces each placeholder with the
stored Fact and returns SEGMENTS (not markup) so the frontend can render a
figure as a button without ever parsing HTML out of model output.

The lint runs BEFORE substitution, on raw model text: at that point every
legitimate figure is still a placeholder, so a money-position digit can only
have been invented. Fail closed — the offending token is redacted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.harness.facts import FactStore

REDACTED_TOKEN = "⟨Zahl entfernt⟩"

CORRECTION_PROMPT_DE = (
    "Ihre letzte Antwort enthielt eine ausgeschriebene Zahl. Zahlen duerfen "
    "ausschliesslich als Platzhalter (z. B. ⟦F1⟧) aus den Werkzeug-Ergebnissen "
    "uebernommen werden. Schreiben Sie die Antwort neu und verwenden Sie nur "
    "Platzhalter, die es wirklich gibt."
)

_PLACEHOLDER_RE = re.compile(r"⟦(F\d+)⟧")

# Money position, in order of specificity:
#   1. a number followed by € / EUR          -> "900 EUR", "44.840,00 €"
#   2. a number with a thousands separator   -> "44.840"
#   3. a number with a decimal comma         -> "1234,50"
# Years (2024) and counts (14) match none of these.
_MONEY_RE = re.compile(
    r"-?\d+(?:[.\s]\d{3})*(?:,\d+)?\s*(?:€|EUR)"
    r"|-?\d{1,3}(?:\.\d{3})+(?:,\d+)?"
    r"|-?\d+,\d+"
)


@dataclass
class ComposedAnswer:
    segments: list[dict] = field(default_factory=list)
    fact_ids: list[str] = field(default_factory=list)
    defects: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.defects


def find_money_defects(text: str) -> list[str]:
    """Money-position numeric tokens in RAW model text — each one a defect."""
    without_placeholders = _PLACEHOLDER_RE.sub("", text)
    return [match.group(0).strip() for match in _MONEY_RE.finditer(without_placeholders)]


def compose(text: str, store: FactStore) -> ComposedAnswer:
    result = ComposedAnswer()
    result.defects.extend(find_money_defects(text))

    cleaned = _MONEY_RE.sub(REDACTED_TOKEN, text) if result.defects else text

    cursor = 0
    for match in _PLACEHOLDER_RE.finditer(cleaned):
        if match.start() > cursor:
            result.segments.append({"type": "text", "text": cleaned[cursor:match.start()]})
        fact_id = match.group(1)
        fact = store.get(fact_id)
        if fact is None:
            result.defects.append(f"Unbekannter Platzhalter {fact_id}")
            result.segments.append({"type": "text", "text": REDACTED_TOKEN})
        else:
            result.segments.append({
                "type": "fact",
                "fact_id": fact.id,
                "display": fact.display,
                "badge": fact.badge,
            })
            if fact.id not in result.fact_ids:
                result.fact_ids.append(fact.id)
        cursor = match.end()

    if cursor < len(cleaned):
        result.segments.append({"type": "text", "text": cleaned[cursor:]})
    return result
