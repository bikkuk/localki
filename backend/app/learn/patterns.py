"""Observations become a counted pattern, or they become a refusal.

Confidence here is a **count and a competitor list**, never a score (spec D6).
"Vierzig Mal so gebucht, zuletzt am 14.03.2026" is something the user can audit;
``0.87`` is something she can only believe — and 5.4 already recorded what
happens when a derived number is presented as certainty it does not carry.

Nothing in this module registers a fact. That is not an omission (D4).
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field

from app.core.config import settings
from app.learn import store
from app.learn.normalize import NORM_VERSION, normalize_key
from app.learn.observations import SCOPES

logger = logging.getLogger(__name__)

# The four things a lookup can say. There is deliberately no fifth that means
# "probably".
KEIN_TREFFER = "KEIN_TREFFER"
ZU_WENIG = "ZU_WENIG"
EINDEUTIG = "EINDEUTIG"
UNEINDEUTIG = "UNEINDEUTIG"
VERSION_KONFLIKT = "VERSION_KONFLIKT"

_SOURCE_LABELS_DE = {
    "KORREKTUR": "von Ihnen korrigiert",
    "BESTAETIGT": "von Ihnen bestaetigt",
    "HISTORIE": "aus Ihren eigenen Buchungen",
}


@dataclass(frozen=True)
class Pattern:
    scope: str
    key_norm: str
    key_raw_last: str
    value: str
    n: int
    first_seen: str
    last_seen: str
    competing: tuple[tuple[str, int], ...] = ()
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class Vorschlag:
    """A proposal — never a fact, never a badge, never automatically applied."""

    outcome: str
    scope: str
    key_raw: str
    key_norm: str
    text_de: str
    pattern: Pattern | None = None
    competing: tuple[tuple[str, int], ...] = field(default=())

    @property
    def is_proposal(self) -> bool:
        return self.outcome in (EINDEUTIG, UNEINDEUTIG)


def _de_date(iso: str) -> str:
    """2026-03-14T09:00:00+00:00 -> 14.03.2026. Falls back to the raw string."""
    head = (iso or "")[:10]
    parts = head.split("-")
    if len(parts) == 3 and all(parts):
        return f"{parts[2]}.{parts[1]}.{parts[0]}"
    return iso or "unbekannt"


def _sources_de(sources: tuple[str, ...]) -> str:
    labels = [_SOURCE_LABELS_DE.get(s, s) for s in sources]
    return ", ".join(dict.fromkeys(labels))


def lookup(project_id: str, scope: str, key_raw: str) -> Vorschlag:
    """Exact key or nothing. No similarity fallback exists here by design.

    Spec §2.1: on this app's own embedder, a vendor's own ``G.m.b.H.``
    spelling scores 0.8922 and a direct competitor scores 0.8263. Refusing on
    an unknown vendor costs the user one confirmation; proposing a competitor's
    Konto costs her a misbooking she may have to defend years later.
    """
    if scope not in SCOPES:
        return Vorschlag(
            outcome=KEIN_TREFFER, scope=scope, key_raw=key_raw, key_norm="",
            text_de=f"Unbekannter Lernbereich „{scope}“.",
        )
    key_norm = normalize_key(key_raw or "")

    # ⚠ The norm-version guard (D3). Aggregating across two normaliser
    # versions splits one key in two: "vierzig Mal" silently becomes
    # "zweiundzwanzig und achtzehn", both fall under the threshold, and a
    # working feature turns itself off without an error anywhere.
    versions = store.distinct_norm_versions(project_id, scope)
    stale = [v for v in versions if v != NORM_VERSION]
    if stale:
        return Vorschlag(
            outcome=VERSION_KONFLIKT, scope=scope, key_raw=key_raw, key_norm=key_norm,
            text_de=(
                "Die gespeicherten Bezeichnungen stammen aus einer aelteren "
                f"Normalisierung (Version {', '.join(str(v) for v in stale)} statt "
                f"{NORM_VERSION}). Bis sie neu berechnet sind, schlage ich nichts vor — "
                "gezaehlt wuerde sonst zweimal dasselbe getrennt. "
                "Bitte scripts\\recompute_learned_keys.py ausfuehren."
            ),
        )

    rows = store.read_observations(project_id, scope, key_norm)
    if not rows:
        return Vorschlag(
            outcome=KEIN_TREFFER, scope=scope, key_raw=key_raw, key_norm=key_norm,
            text_de=(
                f"Zu „{key_raw}“ (Schluessel: {key_norm}) ist noch nichts bestaetigt. "
                "Ich schlage nichts vor, solange ich nichts gezaehlt habe."
            ),
        )

    counts = Counter(row["value"] for row in rows)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    top_value, top_n = ranked[0]
    competing = tuple(ranked[1:])
    winners = [row for row in rows if row["value"] == top_value]
    pattern = Pattern(
        scope=scope,
        key_norm=key_norm,
        key_raw_last=rows[-1]["key_raw"],
        value=top_value,
        n=top_n,
        first_seen=winners[0]["observed_at"],
        last_seen=winners[-1]["observed_at"],
        competing=competing,
        sources=tuple(dict.fromkeys(row["source_kind"] for row in winners)),
    )

    minimum = max(1, int(settings.learn_min_observations))
    if top_n < minimum:
        return Vorschlag(
            outcome=ZU_WENIG, scope=scope, key_raw=key_raw, key_norm=key_norm,
            pattern=pattern, competing=competing,
            text_de=(
                f"Zu „{key_raw}“ liegen erst {top_n} bestaetigte Faelle vor "
                f"(noetig: {minimum}). Ich schlage deshalb nichts vor."
            ),
        )

    quelle = _sources_de(pattern.sources)
    if competing:
        others = "; ".join(f"„{value}“ {n}-mal" for value, n in competing)
        return Vorschlag(
            outcome=UNEINDEUTIG, scope=scope, key_raw=key_raw, key_norm=key_norm,
            pattern=pattern, competing=competing,
            text_de=(
                f"Zu „{key_raw}“ gibt es mehr als eine bestaetigte Zuordnung: "
                f"„{top_value}“ {top_n}-mal, {others}. Zuletzt am "
                f"{_de_date(pattern.last_seen)} ({quelle}). Bitte entscheiden Sie — "
                "ich waehle hier nicht."
            ),
        )

    return Vorschlag(
        outcome=EINDEUTIG, scope=scope, key_raw=key_raw, key_norm=key_norm,
        pattern=pattern,
        text_de=(
            f"Vorschlag zu „{key_raw}“: „{top_value}“. So wurde es {top_n}-mal "
            f"zugeordnet, zuletzt am {_de_date(pattern.last_seen)} ({quelle}). "
            "Das ist ein Vorschlag aus Ihrer eigenen Praxis, keine gepruefte "
            "Groesse — bitte bestaetigen Sie ihn."
        ),
    )
