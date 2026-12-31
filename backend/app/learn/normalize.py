"""Deterministic key identity. Pure, total, versioned — and never approximate.

This module decides whether two spellings name the same thing, and it is the
reason Phase 5.5 does not use an embedding store. Measured 2026-07-31 with
``nomic-embed-text``, the embedder this app already runs:

    Telekom Deutschland GmbH  ↔  Telekom Deutschland G.m.b.H.     0.8922  same
    Telekom Deutschland GmbH  ↔  Telefónica Germany GmbH & Co.    0.8263  NOT same

A 0.066 margin between "the same company written with periods" and "a direct
competitor" is not a threshold, it is noise. Below 0.87 a lookup hands
Telefónica's Konto to a Telekom invoice; above it, the system stops
recognising its own vendor the moment an OCR reads the legal form as
``G.m.b.H.``. There is no third setting, so identity is decided here by rules
that cannot be almost-right.

Nothing in this module does I/O or imports from the rest of the app: it is the
one piece whose correctness the whole phase rests on, and it stays trivially
testable in isolation.
"""

from __future__ import annotations

import re
import unicodedata

# ⚠ Bumping this is a MIGRATION, never an edit (spec D3). ``key_norm`` is stored
# with the version that produced it, and ``patterns.lookup`` refuses to
# aggregate across two versions. Changing the rules silently without a
# recompute repartitions history: "forty times" becomes "twenty-two and
# eighteen", both drop under the observation threshold, and a working feature
# turns itself off with no error anywhere.
NORM_VERSION = 1

# Whole tokens only. Dropping these as substrings would merge every "Agentur"
# into every "AG" — which is why the drop happens after tokenisation and never
# by ``str.replace``.
_LEGAL_FORMS = frozenset({
    "gmbh", "mbh", "gesmbh", "ug", "ag", "kg", "kgaa", "ohg", "gbr", "gmbhcokg",
    "eg", "ev", "ek", "se", "partg", "mbb", "kdoer", "haftungsbeschraenkt",
    # non-German forms — clients can be foreign companies operating in Germany
    "ltd", "inc", "llc", "corp", "plc", "sarl", "bv", "nv", "sa", "spa", "srl",
    "co", "company", "gmbhco",
})

# Connectors are only noise at the edges: "Kegel und Partner" keeps its "und",
# "Müller GmbH & Co. KG" must not end up as "mueller und".
_CONNECTORS = frozenset({"und", "u", "and", "the", "der", "die", "das"})

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})

# A dotted acronym — "g.m.b.h.", "e.K.", "e. K." — collapses to one token
# BEFORE punctuation becomes whitespace. This single rule is what makes the
# 0.8922 pair above resolve exactly, and it is the most load-bearing regex in
# the package.
_ACRONYM = re.compile(r"\b(?:[a-z0-9]\.\s*){2,}")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _fold(raw: str) -> str:
    """NFKC → casefold → German expansion → drop remaining accents.

    Order matters: the umlaut expansion has to run before the accent strip,
    or ``ö`` decomposes to ``o`` + diaeresis and folds to ``o`` instead of
    ``oe`` — which would make "Müller" and "Muller" one vendor and "Müller"
    and "Mueller" two, i.e. exactly backwards for German.
    """
    text = unicodedata.normalize("NFKC", raw).casefold()
    text = text.translate(_UMLAUTS)
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return unicodedata.normalize("NFC", stripped)


def normalize_key(raw: str) -> str:
    """Map a raw name to its lookup key. Total, idempotent, never empty.

    An empty key would collapse every unnamed vendor onto a single pattern,
    so the fallback chain below always yields something. Rejecting a junk key
    is ``observations.record``'s job, not this function's.
    """
    if not isinstance(raw, str):  # defensive: a CSV cell can arrive as anything
        raw = str(raw)

    folded = _fold(raw)
    collapsed = _ACRONYM.sub(lambda m: m.group(0).replace(".", "").replace(" ", "") + " ",
                             folded)
    spaced = _NON_ALNUM.sub(" ", collapsed).strip()
    if not spaced:
        # Nothing alphanumeric survived ("...", "&"). Fall back to the folded
        # form rather than to "" — see the docstring.
        fallback = " ".join(folded.split())
        return fallback or "?"

    tokens = spaced.split()
    kept = [tok for tok in tokens if tok not in _LEGAL_FORMS]
    while kept and kept[0] in _CONNECTORS:
        kept.pop(0)
    while kept and kept[-1] in _CONNECTORS:
        kept.pop()
    if not kept:
        # The name was nothing but its legal form ("GmbH"). Keep what was
        # written; it is a poor key, but a shared empty one is far worse.
        return spaced
    return " ".join(kept)
