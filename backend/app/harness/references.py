"""Pointers inside a retrieved passage, and what may be done about each.

A passage that says "siehe Anlage 2" or "nach § 15 Abs. 1 UStG" is not an
answer — it is a redirection. Left alone, the model fills the gap from what it
already believes, which is the one failure mode this harness exists to stop.

The two kinds need opposite handling, and conflating them would be worse than
doing nothing:

  * **internal** — Anlage, Anhang, Abschnitt, Ziffer, Tabelle, Seite. The
    target is in this Mandant's own corpus. Fetch it deterministically and put
    it in front of the model.
  * **statute** — §, Art., and the German code abbreviations. The target is a
    law. It is NOT in the corpus and never will be, and qwen2.5 knows German
    tax law approximately enough to paraphrase it convincingly. So it is never
    fetched and always flagged: naming the reference is allowed, reciting its
    content from memory is not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# One extra retrieval round, a handful of targets. A document that points at a
# dozen annexes is not an invitation to fetch a dozen documents into a context
# window that is already the scarcest thing in this app.
MAX_RESOLVED = 3

_INTERNAL_WORDS = (
    "Anlage", "Anlagen", "Anhang", "Abschnitt", "Kapitel", "Ziffer",
    "Punkt", "Tabelle", "Uebersicht", "Übersicht", "Seite",
)

# "Anlage 2", "Abschnitt 4.2", "Ziffer 3b"
_INTERNAL_RE = re.compile(
    r"\b(" + "|".join(_INTERNAL_WORDS) + r")\s+(\d+(?:[.\-]\d+)*[a-z]?)\b"
)

# "§ 15 Abs. 1 UStG", "§§ 238 ff. HGB", "§ 4 Nr. 21", "Art. 23 DSGVO"
_STATUTE_RE = re.compile(
    r"(§{1,2}\s*\d+[a-z]?(?:\s*(?:Abs\.|Absatz|Satz|Nr\.|Nummer|ff\.|f\.)\s*\d*[a-z]?)*"
    r"(?:\s+[A-ZÄÖÜ][A-Za-zÄÖÜäöüß]{1,9}(?:G|O|B|V))?"
    r"|Art\.\s*\d+[a-z]?(?:\s+[A-ZÄÖÜ][A-Za-zÄÖÜäöüß]{2,})?)"
)


@dataclass(frozen=True)
class Reference:
    kind: str    # "internal" | "statute"
    text: str

    @property
    def resolvable(self) -> bool:
        return self.kind == "internal"


# A target LABELS itself — "Anlage 2: Aufstellung der …" — whereas a citation
# mentions it inside a sentence: "…findet sich in Anlage 2." Position alone
# does not separate the two, because a short citing sentence also puts the
# phrase near the front. What separates them is the punctuation after it.
PRESENTS_WITHIN = 80
_LABEL_ENDINGS = {":", "-", "–", "—", ""}


def presents(text: str, phrase: str) -> bool:
    """Does this passage look like the reference's TARGET rather than a citation?"""
    normalised = " ".join((text or "").lower().split())
    needle = " ".join((phrase or "").lower().split())
    if not needle:
        return False
    position = normalised.find(needle)
    if position < 0 or position > PRESENTS_WITHIN:
        return False
    if position == 0:
        return True
    tail = normalised[position + len(needle):].lstrip()
    return (tail[:1] or "") in _LABEL_ENDINGS


def find_references(text: str) -> list[Reference]:
    """Every distinct pointer in ``text``, in the order it first appears."""
    found: list[Reference] = []
    seen: set[str] = set()

    for match in _STATUTE_RE.finditer(text or ""):
        label = " ".join(match.group(0).split())
        if label.lower() not in seen:
            seen.add(label.lower())
            found.append(Reference("statute", label))

    for match in _INTERNAL_RE.finditer(text or ""):
        label = f"{match.group(1)} {match.group(2)}"
        if label.lower() not in seen:
            seen.add(label.lower())
            found.append(Reference("internal", label))

    return found
