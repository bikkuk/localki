"""Query expansion across the German/English seam that runs *inside* one document.

BUG-F03: The user asked "Gibt es Vorauszahlungen?" and was
told nothing was found. The same document, asked in English for "prepayments",
returned three quarterly payments. The label in the file came from an SAP
export, and SAP writes its column headers in English inside an otherwise German
document — so this is not a one-off, it is the normal shape of her corpus.

Two things follow, and both are the reason this module is not just a dict:

1. **The map has to work in both directions.** the user asks in German about English
   labels *and* in English ("does the company own real estate?") about German
   ones (BUG-F04). Each JSON entry is therefore read as one group of equal
   spellings, not as key → translation.
2. **Matching has to survive German inflection.** ``Grundstück`` in the map must
   fire on ``Grundstücke`` in the question, or F04 fails on the exact word the user
   used. Both sides are folded (NFKC → casefold → umlaut expansion, the same
   rules as ``app.learn.normalize``) and stripped of ONE plural suffix, with a
   length floor so ``Steuer`` does not decay to ``st``.

This is expansion, never identity: adding a term can only widen retrieval, so
an over-eager match costs a little BM25 noise, not a wrong answer. That is why
approximate stemming is acceptable here and would not be in ``learn.normalize``.
"""

from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

_SYNONYMS_PATH = Path(__file__).parent.parent / "config" / "synonyms_de_en.json"
_SYNONYMS: dict[str, list[str]] = json.loads(_SYNONYMS_PATH.read_text(encoding="utf-8"))

# A query is embedded and BM25-scored; both degrade if the expansion dwarfs the
# question. Groups are appended whole and in match order, then cut here.
_MAX_APPENDED_TERMS = 12

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_WORD = re.compile(r"[a-z0-9]+")

# Only plural/inflection endings, and only one of them. "er" is deliberately
# absent: it would take "Steuer" apart, and the floor below is not enough to
# stop it in longer compounds.
_SUFFIXES = ("en", "e", "n", "s")
_MIN_STEM = 5


@lru_cache(maxsize=200_000)
def _stem(token: str) -> str:
    """Cached: the BM25 index is rebuilt over the whole project whenever its
    chunk set changes, and a corpus of any size is a few thousand distinct
    words repeated."""
    for suffix in _SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= _MIN_STEM:
            return token[: -len(suffix)]
    return token


def fold_tokens(text: str) -> list[str]:
    """Lowercase, umlaut-folded, lightly de-inflected words.

    Also used as the BM25 tokeniser (``KnowledgeService._bm25_tokens``) so the
    corpus, the question and this map are cut the same way. Applied to one side
    only it would do nothing at all: BM25 matches tokens literally.
    """
    folded = unicodedata.normalize("NFKC", text).casefold().translate(_UMLAUTS)
    return [_stem(word) for word in _WORD.findall(folded)]


def _build_index() -> tuple[dict[str, list[str]], int]:
    """Every spelling in a group points at every other spelling in that group.

    A term can sit in two groups ("liabilities" is both Verbindlichkeiten and
    Fremdkapital), so entries merge instead of overwriting — dropping one would
    silently disable whichever group loaded first.
    """
    index: dict[str, list[str]] = {}
    longest = 1
    for german, english in _SYNONYMS.items():
        group = [german, *english]
        for member in group:
            stems = fold_tokens(member)
            if not stems:
                continue
            longest = max(longest, len(stems))
            bucket = index.setdefault(" ".join(stems), [])
            for other in group:
                if other != member and other not in bucket:
                    bucket.append(other)
    return index, longest


_INDEX, _MAX_NGRAM = _build_index()


def expand_query(query: str) -> str:
    """Append every known spelling of the tax terms found in ``query``.

    Returns the query unchanged when nothing matches, so a caller cannot tell
    the difference between "no synonyms" and "feature off".
    """
    added = expansion_terms(query)
    return f"{query} {' '.join(added)}" if added else query


def expansion_terms(query: str) -> list[str]:
    """The added terms alone, in match order, deduplicated."""
    stems = fold_tokens(query)
    added: list[str] = []
    for start in range(len(stems)):
        for size in range(min(_MAX_NGRAM, len(stems) - start), 0, -1):
            for term in _INDEX.get(" ".join(stems[start : start + size]), ()):
                if term not in added:
                    added.append(term)
    return added[:_MAX_APPENDED_TERMS]
