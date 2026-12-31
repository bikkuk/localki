"""Append-only writes, and the enum that decides what may ever be learned.

The one thing worth understanding in this module is what is *missing* from
``SourceKind``. See its comment.
"""

from __future__ import annotations

import logging
from enum import Enum

from app.learn import store
from app.learn.normalize import NORM_VERSION, normalize_key

logger = logging.getLogger(__name__)


class SourceKind(str, Enum):
    """Where an observation is allowed to come from — all three are the user."""

    KORREKTUR = "KORREKTUR"    # she wrote a correction
    BESTAETIGT = "BESTAETIGT"  # she accepted a proposal
    HISTORIE = "HISTORIE"      # imported from her own completed bookings

    # ⚠ There is deliberately no member for model output, and there must never
    # be one (spec 5.5 D5). A system that learns from its own unconfirmed
    # answers compounds its errors AND grows more confident as it does, which
    # is the only failure in this design with no natural detection point: the
    # wrong Konto would arrive with a count behind it. The absence of this
    # member is the enforcement — there is no value to pass, therefore no code
    # path to write. An AST test keeps it absent, because a grep guard would
    # trip on this very comment.


# Closed set. A scope outside it is a programming error, not a new feature.
SCOPES = frozenset({
    "buchung.konto",           # Lieferant -> Sachkonto  (5.7's highest-value case)
    "buchung.gegenkonto",      # Lieferant -> Gegenkonto (5.7a D4)
    "buchung.bu_schluessel",   # Lieferant -> BU-Schluessel
    "ablage.mandant",          # Dokumentmerkmal -> Mandant
})


class LearnInputError(ValueError):
    """The caller passed something that must not become an observation."""


def record(
    project_id: str,
    scope: str,
    key_raw: str,
    value: str,
    source_kind: SourceKind | str,
    source_ref: str,
    *,
    batch_id: str = "",
    observed_at: str = "",
) -> int:
    """Append one observation. Raises rather than storing something unusable."""
    if not (project_id or "").strip():
        raise LearnInputError("Ohne Mandant kann nichts gelernt werden.")
    if scope not in SCOPES:
        raise LearnInputError(
            f"Unbekannter Lernbereich „{scope}“. Erlaubt: {', '.join(sorted(SCOPES))}."
        )
    try:
        kind = SourceKind(source_kind)
    except ValueError:
        raise LearnInputError(
            f"Unzulaessige Herkunft „{source_kind}“. Gelernt wird nur, was Frau "
            "die Nutzerin korrigiert, bestaetigt oder selbst gebucht hat."
        ) from None
    key_raw = (key_raw or "").strip()
    if not key_raw:
        raise LearnInputError("Ohne Bezeichnung gibt es keinen Schluessel.")
    value = (value or "").strip()
    if not value:
        # An empty Konto is not a weak observation, it is no observation.
        raise LearnInputError("Ein leerer Wert wird nicht gelernt.")

    return store.insert_observation(
        project_id=project_id,
        scope=scope,
        key_raw=key_raw,
        key_norm=normalize_key(key_raw),
        norm_version=NORM_VERSION,
        value=value,
        source_kind=kind.value,
        source_ref=(source_ref or "").strip(),
        batch_id=batch_id,
        observed_at=observed_at,
    )
