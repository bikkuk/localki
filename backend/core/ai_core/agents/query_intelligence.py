from __future__ import annotations
import re
from enum import Enum


class QueryMode(str, Enum):
    RETRIEVAL = "RETRIEVAL"
    DOCUMENT = "DOCUMENT"
    COMPARISON = "COMPARISON"
    HELP = "HELP"


_HELP_TRIGGERS = [
    "how do i", "how do you", "can you", "what can you do",
    "how does this work", "how does it work",
    "wie kann ich", "wie funktioniert", "was kannst du",
    "wie exportiere", "wie vergleiche", "wie lade",
    "welche dateitypen", "welche formate", "welche datei",
    "what file types", "what formats",
    "help", "hilfe", "tutorial",
]

_COMPARISON_TRIGGERS = [
    "compare", "vergleich", "vergleiche",
    "unterschied", "difference", "differences",
    "changed", "geändert", "geaendert",
    "vorjahr", "last year", " vs ", " versus ",
    "abweichung", "deviation", "abweichungen",
    "unterscheiden", "verglichen mit",
]

_DOCUMENT_TRIGGERS = [
    "zusammenfassen", "zusammenfassung", "fasse zusammen", "fass zusammen",
    "summarize", "summarise", "summary", "summarize all",
    "überblick", "uberblick", "übersicht", "ubersicht",
    "overview", "all chapters", "alle kapitel",
    "everything about", "alles über", "alles zu", "alles darin",
    "was steht", "was enthält", "was enthaelt",
    "worum geht es", "what is this about", "what does this cover",
    "zeig mir alles", "show me everything",
    "gesamtinhalt", "inhaltsangabe", "inhaltsübersicht",
]


class QueryIntelligence:
    def extract_year_range(self, query: str) -> list[str] | None:
        """Return sorted list of fiscal year strings if query spans multiple years, else None."""
        years = sorted(set(int(y) for y in re.findall(r'\b(19\d{2}|20\d{2})\b', query)))
        if len(years) < 2:
            return None
        return [str(y) for y in range(years[0], years[-1] + 1)]

    def classify(self, query: str) -> QueryMode:
        q = query.lower().strip()

        for trigger in _HELP_TRIGGERS:
            if trigger in q:
                return QueryMode.HELP

        for trigger in _COMPARISON_TRIGGERS:
            if trigger in q:
                return QueryMode.COMPARISON

        for trigger in _DOCUMENT_TRIGGERS:
            if trigger in q:
                return QueryMode.DOCUMENT

        return QueryMode.RETRIEVAL

    def rewrite(self, query: str) -> tuple[str, bool]:
        """Return (rewritten_query, was_rewritten).
        Rewrites only when query is clearly too short or ambiguous.
        """
        q = query.strip()
        words = q.split()

        # Preserve exact legal/code references unchanged
        if re.search(r'§\s*\d+|EStG|UStG|HGB|GmbH|KStG|AO\b', q, re.IGNORECASE):
            return query, False

        # Single word or two words with no obvious subject — expand
        if len(words) <= 2 and not re.search(r'\d{4}', q):
            rewritten = f"Was sind die relevanten Informationen zu '{q}' in den vorliegenden Dokumenten?"
            return rewritten, True

        # "everything" or "alles" alone
        if q.lower() in ("everything", "alles", "alles davon", "alles darin"):
            return "Was sind die wichtigsten Themen in diesem Dokument?", True

        return query, False
