"""Gather, propose, validate, write, log — in that order, and refuse early.

The profile is loaded FIRST, before anything touches the disk: an export that
cannot be valid must fail before it creates a file she might import anyway (D1).

Files are never overwritten (D10). A re-run that clobbers the batch she has
already imported into DATEV is unrecoverable — DATEV has the bookings, we would
have lost the record of what we sent, and the 10-year retention duty makes that
the wrong kind of tidy.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.datev import extf, report, store, validate
from app.datev import profile as profile_mod
from app.datev.proposal import Beleg, propose

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExportErgebnis:
    pfad: Path | None
    zeilen: int
    ausgeschlossen: int
    bericht_de: str


def _next_path(export_dir: Path, von: str, bis: str) -> Path:
    export_dir.mkdir(parents=True, exist_ok=True)
    index = 1
    while True:
        candidate = export_dir / f"EXTF_Buchungsstapel_{von}_{bis}_{index}.csv"
        if not candidate.exists():
            return candidate
        index += 1


def run(project_id: str, belegart: str, von: str, bis: str, belege: list[Beleg],
        export_dir: Path) -> ExportErgebnis:
    # Her setup first, before any file exists.
    profile = profile_mod.load(project_id)

    ergebnis = propose(project_id, profile, belegart, belege, von, bis)
    if not ergebnis.buchungen:
        return ExportErgebnis(None, 0, len(ergebnis.ausschluesse),
                              report.build(ergebnis, None))

    # Checked before rendering so the refusal can name the offending text.
    validate.check_encodable(
        [b.buchungstext for b in ergebnis.buchungen]
        + [b.belegfeld1 for b in ergebnis.buchungen]
    )

    erzeugt_am = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "000"
    raw = extf.render(profile, belegart, von, bis, list(ergebnis.buchungen), erzeugt_am)
    validate.check(raw, profile)

    pfad = _next_path(export_dir, von, bis)
    pfad.write_bytes(raw)
    store.record_export(project_id, pfad.name, belegart, von, bis,
                        len(ergebnis.buchungen), len(ergebnis.ausschluesse))
    logger.info("DATEV-Export: %s Zeile(n) nach %s, %s ausgeschlossen",
                len(ergebnis.buchungen), pfad.name, len(ergebnis.ausschluesse))
    return ExportErgebnis(pfad, len(ergebnis.buchungen), len(ergebnis.ausschluesse),
                          report.build(ergebnis, pfad.name))
