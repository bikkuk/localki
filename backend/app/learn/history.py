"""Her own completed bookings, imported as counted history.

Without this, the observation threshold means the layer does nothing useful
for months and 5.7's "forty times" arrives in year two (spec D11).

⚠ **A malformed row refuses the whole batch.** It is not skipped. A partially
imported history is a wrong count, a wrong count is a wrong proposal, and a
wrong proposal is a misbooking with a number behind it — this is 2.1's
refuse-don't-truncate rule at the point where truncation would be silent.
"""

from __future__ import annotations

import csv
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.learn.observations import SourceKind, record

logger = logging.getLogger(__name__)

# Semicolon-separated, because that is what DATEV and German Excel produce.
DELIMITER = ";"
REQUIRED_COLUMNS = ("lieferant", "beleg_nr")
# column -> scope. A column outside this map is ignored, not guessed at.
VALUE_COLUMNS = {
    "konto": "buchung.konto",
    # 5.7a D4: the Gegenkonto is learned per vendor exactly like the Konto. The
    # alternative -- a per-Belegart default in the DATEV profile -- is an
    # accounting judgment this project has no authority to make.
    "gegenkonto": "buchung.gegenkonto",
    "bu_schluessel": "buchung.bu_schluessel",
}

_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DE_DATE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")


class HistoryImportError(ValueError):
    """The file cannot be imported as written. Nothing was stored."""


@dataclass
class ImportReport:
    batch_id: str
    rows_read: int = 0
    observations_written: int = 0
    already_present: int = 0

    def as_text_de(self) -> str:
        return (
            f"Stapel „{self.batch_id}“: {self.rows_read} Zeile(n) gelesen, "
            f"{self.observations_written} Beobachtung(en) uebernommen, "
            f"{self.already_present} bereits vorhanden."
        )


def _iso_date(raw: str, line_no: int) -> str:
    text = (raw or "").strip()
    if not text:
        raise HistoryImportError(
            f"Zeile {line_no}: Belegdatum fehlt. Der Stapel wurde nicht importiert."
        )
    match = _ISO_DATE.match(text)
    if match:
        year, month, day = match.groups()
    else:
        match = _DE_DATE.match(text)
        if not match:
            raise HistoryImportError(
                f"Zeile {line_no}: Belegdatum „{text}“ ist weder TT.MM.JJJJ noch "
                "JJJJ-MM-TT. Der Stapel wurde nicht importiert."
            )
        day, month, year = match.groups()
    try:
        from datetime import date

        date(int(year), int(month), int(day))
    except ValueError:
        raise HistoryImportError(
            f"Zeile {line_no}: Belegdatum „{text}“ gibt es nicht. "
            "Der Stapel wurde nicht importiert."
        ) from None
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}T00:00:00+00:00"


def read_rows(path: Path | str) -> list[dict]:
    """Parse and validate the whole file before a single row is stored."""
    path = Path(path)
    if not path.exists():
        raise HistoryImportError(f"Datei nicht gefunden: {path}")
    with open(path, encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter=DELIMITER)
        headers = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
        missing = [c for c in REQUIRED_COLUMNS if c not in headers]
        if missing:
            raise HistoryImportError(
                "Die Datei braucht die Spalten "
                f"{', '.join(REQUIRED_COLUMNS)} (fehlt: {', '.join(missing)})."
            )
        if not any(c in headers for c in VALUE_COLUMNS):
            raise HistoryImportError(
                "Die Datei enthaelt keine lernbare Spalte "
                f"({', '.join(VALUE_COLUMNS)})."
            )

        rows: list[dict] = []
        for line_no, raw in enumerate(reader, start=2):
            row = {(k or "").strip().lower(): (v or "").strip()
                   for k, v in raw.items() if k}
            if not any(row.values()):
                continue
            lieferant = row.get("lieferant", "")
            beleg_nr = row.get("beleg_nr", "")
            if not lieferant:
                raise HistoryImportError(
                    f"Zeile {line_no}: Lieferant fehlt. Der Stapel wurde nicht importiert."
                )
            if not beleg_nr:
                raise HistoryImportError(
                    f"Zeile {line_no}: Belegnummer fehlt — ohne sie kann ein erneuter "
                    "Import nicht erkannt werden. Der Stapel wurde nicht importiert."
                )
            values = {col: row.get(col, "") for col in VALUE_COLUMNS if row.get(col, "")}
            if not values:
                raise HistoryImportError(
                    f"Zeile {line_no}: keine der Spalten {', '.join(VALUE_COLUMNS)} "
                    "ist gefuellt. Der Stapel wurde nicht importiert."
                )
            rows.append({
                "line_no": line_no,
                "lieferant": lieferant,
                "beleg_nr": beleg_nr,
                "observed_at": _iso_date(row.get("beleg_datum", ""), line_no),
                "values": values,
            })
    if not rows:
        raise HistoryImportError("Die Datei enthaelt keine Datenzeilen.")
    return rows


def import_csv(project_id: str, path: Path | str, batch_id: str) -> ImportReport:
    """Import a batch. Idempotent through ``ux_learned_obs_batch``."""
    batch_id = (batch_id or "").strip()
    if not batch_id:
        raise HistoryImportError(
            "Ohne Stapelkennung waere ein zweiter Import nicht von einem "
            "ersten zu unterscheiden."
        )
    rows = read_rows(path)   # everything validated before anything is written
    report = ImportReport(batch_id=batch_id, rows_read=len(rows))
    for row in rows:
        for column, value in row["values"].items():
            try:
                record(
                    project_id=project_id,
                    scope=VALUE_COLUMNS[column],
                    key_raw=row["lieferant"],
                    value=value,
                    source_kind=SourceKind.HISTORIE,
                    source_ref=f"{row['beleg_nr']}:{column}",
                    batch_id=batch_id,
                    observed_at=row["observed_at"],
                )
                report.observations_written += 1
            except sqlite3.IntegrityError:
                # Same batch, same Beleg, same column — this file was already
                # imported. Re-running must not change a single count.
                report.already_present += 1
    return report
