from __future__ import annotations
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone

GERMAN_KEY_TERMS = {
    'bilanz', 'steuer', 'umsatz', 'gewinn', 'verlust', 'jahresabschluss',
    'betriebsprüfung', 'steuerbescheid', 'vertrag', 'vollmacht', 'urteil',
    'beschluss', 'gutachten', 'lohnabrechnung', 'arbeitsvertrag', 'personalakte',
    'zeugnis', 'krankmeldung', 'buchung', 'konto', 'forderung', 'verbindlichkeit',
    'abschreibung', 'rückstellung', 'eigenkapital', 'fremdkapital',
}


@dataclass
class MemoryEntry:
    query: str
    answer_snippet: str
    timestamp: float = field(default_factory=lambda: datetime.now(timezone.utc).timestamp())
    weight: float = 1.0


class ConversationMemory:
    def __init__(self, decay_rate: float = 0.001, short_term_size: int = 4):
        self.decay_rate = decay_rate
        self.short_term_size = short_term_size
        self._entries: list[MemoryEntry] = []

    def remember(self, query: str, answer_snippet: str) -> None:
        boost = 1.3 if any(t in query.lower() for t in GERMAN_KEY_TERMS) else 1.0
        entry = MemoryEntry(query=query, answer_snippet=answer_snippet, weight=boost)
        seen = {e.query for e in self._entries}
        if query not in seen:
            self._entries.append(entry)

    def _calculate_importance(self, entry: MemoryEntry, now: float) -> float:
        """Time-decayed importance score for a memory entry."""
        age = now - entry.timestamp
        return entry.weight * math.exp(-self.decay_rate * age)

    def get_context(self, now: float | None = None) -> list[MemoryEntry]:
        if not self._entries:
            return []
        t = now or datetime.now(timezone.utc).timestamp()
        scored = [(self._calculate_importance(e, t), e) for e in self._entries]
        scored.sort(key=lambda x: x[0], reverse=True)
        return [e for _, e in scored[: self.short_term_size]]

    def clear(self) -> None:
        self._entries.clear()
