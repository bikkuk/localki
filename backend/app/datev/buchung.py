"""What a booking is, and where each of its fields came from.

There are four provenances and none of them is the model (spec 5.7a D2). That
is the whole phase: a Konto the assistant invented and a Konto she has booked
forty times look identical in a CSV, and only one of them is defensible to the
Finanzamt years later. ``Provenienz`` is what keeps them distinguishable right
up to the moment the row is written.

Money is ``Decimal``. A workbook engine that fought for 44.840,00 € must not
lose the last cent to binary floating point on the way out (D8) — so a float
is a TypeError here, not a silent conversion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

SOLL = "S"
HABEN = "H"

_TTMM = re.compile(r"^(0[1-9]|[12]\d|3[01])(0[1-9]|1[0-2])$")


class Provenienz:
    """Where a field's value came from. There is deliberately no fifth member."""

    REGEL = "REGEL"            # a deterministic rule in this codebase
    MUSTER = "MUSTER"          # her own counted history (learn.patterns, EINDEUTIG)
    BESTAETIGT = "BESTAETIGT"  # she confirmed it herself
    PROFIL = "PROFIL"          # her DATEV setup (profile.py)

    ALL = (REGEL, MUSTER, BESTAETIGT, PROFIL)


class Belegart:
    EINGANG = "EINGANG"    # Eingangsrechnung
    AUSGANG = "AUSGANG"    # Ausgangsrechnung

    ALL = (EINGANG, AUSGANG)


@dataclass(frozen=True)
class Feld:
    """One value plus the reason it is allowed to be in a DATEV file."""

    value: str
    provenienz: str
    anzahl: int = 0     # how many observations backed it, when MUSTER

    def __post_init__(self):
        if self.provenienz not in Provenienz.ALL:
            raise ValueError(f"Unbekannte Provenienz: {self.provenienz!r}")
        if not str(self.value).strip():
            raise ValueError("Ein leeres Feld ist kein Feld.")


@dataclass(frozen=True)
class Buchung:
    umsatz: Decimal
    soll_haben: str
    konto: Feld
    gegenkonto: Feld
    bu_schluessel: Feld
    belegdatum: str      # TTMM
    belegfeld1: str
    buchungstext: str
    belegart: str

    def __post_init__(self):
        if isinstance(self.umsatz, bool) or not isinstance(self.umsatz, Decimal):
            raise TypeError(
                "Betraege sind Decimal, niemals float (5.7a D8): "
                f"{type(self.umsatz).__name__}"
            )
        if self.umsatz <= 0:
            raise ValueError(
                "Der Umsatz ist im DATEV-Format immer positiv; die Richtung "
                "steht allein im Soll/Haben-Kennzeichen."
            )
        if self.soll_haben not in (SOLL, HABEN):
            raise ValueError(f"Soll/Haben ist S oder H, nicht {self.soll_haben!r}")
        if not _TTMM.match(str(self.belegdatum)):
            raise ValueError(
                f"Belegdatum muss TTMM sein (z. B. 2102), nicht {self.belegdatum!r}"
            )
        if self.belegart not in Belegart.ALL:
            raise ValueError(f"Unbekannte Belegart: {self.belegart!r}")

    @property
    def umsatz_de(self) -> str:
        """1234,56 — comma, two places, no thousands separator (spec §2)."""
        return f"{self.umsatz.quantize(Decimal('0.01'))}".replace(".", ",")
