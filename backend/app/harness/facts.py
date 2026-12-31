"""Per-turn fact store: every figure the harness shows, with its provenance.

The model never writes a figure. Tool results register facts here; the model
refers to them as ``⟦F1⟧``; ``compose.py`` substitutes the stored display
value. A number that reaches the screen without passing through this store is
a defect by construction, not a matter of prompt discipline.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Badge = Literal["VERIFIZIERT", "UNGEPRUEFT", "ERKANNT"]

# Weakest wins when a derived figure combines several inputs: an OCR'd or
# unverified input can never be laundered into a VERIFIZIERT result.
_BADGE_RANK: dict[str, int] = {"UNGEPRUEFT": 1, "ERKANNT": 2, "VERIFIZIERT": 3}


class UnknownFactError(KeyError):
    """Raised when a fact id is referenced that was never registered."""


@dataclass(frozen=True)
class FactSource:
    tool: str
    file: str = ""
    sheet: str = ""
    calc: str = ""
    cells: tuple[str, ...] = ()
    sql: str = ""
    route: str = ""
    # OCR provenance (5.3). An ERKANNT figure has a page, a box and a
    # confidence where a spreadsheet figure has a sheet and a cell. Defaulted,
    # so every existing construction site is untouched.
    page: int = 0
    bbox: tuple[float, ...] = ()
    confidence: float = 0.0

    def as_dict(self) -> dict:
        return {
            "tool": self.tool,
            "file": self.file,
            "sheet": self.sheet,
            "calc": self.calc,
            "cells": list(self.cells),
            "sql": self.sql,
            "route": self.route,
            "page": self.page,
            "bbox": list(self.bbox),
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class Fact:
    id: str
    value: float
    display: str
    badge: Badge
    source: FactSource

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "value": self.value,
            "display": self.display,
            "badge": self.badge,
            "source": self.source.as_dict(),
        }


def _german_separators(text: str) -> str:
    return text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def format_money_de(value: float) -> str:
    """1234.5 -> '1.234,50 €' (German separators, always two decimals)."""
    return f"{_german_separators(f'{value:,.2f}')} €"


def format_percent_de(value: float) -> str:
    return f"{_german_separators(f'{value:,.2f}')} %"


class FactStore:
    """Facts of ONE turn. Never shared between turns or Mandanten."""

    def __init__(self) -> None:
        self._facts: dict[str, Fact] = {}
        self._counter = 0

    def register(
        self,
        value: float,
        badge: Badge,
        source: FactSource,
        display: str | None = None,
    ) -> Fact:
        self._counter += 1
        fact = Fact(
            id=f"F{self._counter}",
            value=float(value),
            display=display or format_money_de(float(value)),
            badge=badge,
            source=source,
        )
        self._facts[fact.id] = fact
        return fact

    def get(self, fact_id: str) -> Fact | None:
        return self._facts.get(fact_id)

    def all(self) -> list[Fact]:
        return list(self._facts.values())

    def _require(self, fact_id: str) -> Fact:
        fact = self._facts.get(fact_id)
        if fact is None:
            raise UnknownFactError(fact_id)
        return fact

    def derive(self, op: str, fact_ids: list[str]) -> Fact:
        inputs = [self._require(fid) for fid in fact_ids]
        if op == "diff":
            if len(inputs) != 2:
                raise ValueError("diff braucht genau zwei Werte.")
            value = inputs[0].value - inputs[1].value
            calc = f"{inputs[0].display} − {inputs[1].display}"
            display = format_money_de(value)
        elif op == "sum":
            if len(inputs) < 2:
                raise ValueError("sum braucht mindestens zwei Werte.")
            value = sum(item.value for item in inputs)
            calc = " + ".join(item.display for item in inputs)
            display = format_money_de(value)
        elif op == "pct_change":
            if len(inputs) != 2:
                raise ValueError("pct_change braucht genau zwei Werte (alt, neu).")
            if inputs[0].value == 0:
                raise ZeroDivisionError(
                    "Prozentuale Veraenderung gegenueber 0 ist undefiniert."
                )
            value = (inputs[1].value - inputs[0].value) / inputs[0].value * 100.0
            calc = f"({inputs[1].display} − {inputs[0].display}) / {inputs[0].display}"
            display = format_percent_de(value)
        else:
            raise ValueError(f"Unbekannte Rechenart: {op}")

        badge: Badge = min(inputs, key=lambda f: _BADGE_RANK[f.badge]).badge
        cells: tuple[str, ...] = tuple(
            dict.fromkeys(cell for item in inputs for cell in item.source.cells)
        )
        return self.register(
            value,
            badge,
            FactSource(
                tool="facts.derive",
                file="berechnet",
                sheet=f"aus {len(inputs)} Werten",
                calc=calc,
                cells=cells,
            ),
            display=display,
        )
