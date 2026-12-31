"""Her DATEV setup, entered once — and refused when incomplete (spec 5.7a D1).

Beraternummer, Mandantennummer, Wirtschaftsjahr and Sachkontenlaenge are not
things this app can derive, measure or guess. A wrong one is a rejected import
at her desk, so an absent one is a refusal here rather than a default. That is
also what turns "SKR03 or SKR04?" from a blocker into a field she fills once.

``db_path()`` is a function, not a module constant, for the reason 5.2 was
caught by: ``settings.central_db_path`` resolves once at construction, so a
test that rebases ``RAG_APP_HOME`` alone would still write production.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.core.central_db import connect
from app.core.config import settings

logger = logging.getLogger(__name__)

KONTENRAHMEN = ("SKR03", "SKR04")
SACHKONTENLAENGEN = (4, 5, 6, 7, 8)

_LABELS_DE = {
    "beraternummer": "Beraternummer",
    "mandantennummer": "Mandantennummer",
    "wirtschaftsjahr_beginn": "Beginn des Wirtschaftsjahres",
    "sachkontenlaenge": "Sachkontenlänge",
    "kontenrahmen": "Kontenrahmen (SKR03 oder SKR04)",
    "waehrung": "Währung",
}

_DIGITS = re.compile(r"^\d+$")
_YYYYMMDD = re.compile(r"^\d{8}$")


class ProfileIncompleteError(RuntimeError):
    """The DATEV setup is not filled in. Never a default, always a refusal."""


@dataclass(frozen=True)
class DatevProfile:
    project_id: str
    beraternummer: str
    mandantennummer: str
    wirtschaftsjahr_beginn: str   # YYYYMMDD
    sachkontenlaenge: int
    kontenrahmen: str             # SKR03 | SKR04
    waehrung: str


def db_path() -> Path:
    return Path(settings.central_db_path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate(fields: dict) -> None:
    missing = [
        _LABELS_DE[key] for key in _LABELS_DE
        if not str(fields.get(key, "") or "").strip()
    ]
    if missing:
        raise ProfileIncompleteError(
            "Die DATEV-Einstellungen dieses Mandanten sind unvollständig. "
            "Es fehlt: " + ", ".join(missing) + ". "
            "Ohne diese Angaben weist DATEV den Import zurück, deshalb wird "
            "keine Datei erzeugt."
        )
    if not _DIGITS.match(str(fields["beraternummer"])):
        raise ProfileIncompleteError("Die Beraternummer darf nur Ziffern enthalten.")
    if not _DIGITS.match(str(fields["mandantennummer"])):
        raise ProfileIncompleteError("Die Mandantennummer darf nur Ziffern enthalten.")
    if not _YYYYMMDD.match(str(fields["wirtschaftsjahr_beginn"])):
        raise ProfileIncompleteError(
            "Der Beginn des Wirtschaftsjahres muss als JJJJMMTT angegeben werden, "
            "z. B. 20260101."
        )
    try:
        datetime.strptime(str(fields["wirtschaftsjahr_beginn"]), "%Y%m%d")
    except ValueError as exc:
        raise ProfileIncompleteError(
            f"„{fields['wirtschaftsjahr_beginn']}“ ist kein gültiges Datum "
            f"(erwartet JJJJMMTT, z. B. 20260101)."
        ) from exc
    if str(fields["kontenrahmen"]) not in KONTENRAHMEN:
        raise ProfileIncompleteError(
            "Der Kontenrahmen muss SKR03 oder SKR04 sein. Ein anderer Wert wird "
            "weder angenommen noch ersetzt."
        )
    try:
        laenge = int(fields["sachkontenlaenge"])
    except (TypeError, ValueError) as exc:
        raise ProfileIncompleteError(
            "Die Sachkontenlänge muss eine Zahl zwischen 4 und 8 sein."
        ) from exc
    if laenge not in SACHKONTENLAENGEN:
        raise ProfileIncompleteError(
            "Die Sachkontenlänge muss zwischen 4 und 8 liegen."
        )


def save(project_id: str, **fields) -> None:
    _validate(fields)
    conn = connect(db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO datev_profile (project_id, beraternummer, mandantennummer,"
            " wirtschaftsjahr_beginn, sachkontenlaenge, kontenrahmen, waehrung,"
            " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(project_id) DO UPDATE SET"
            " beraternummer = excluded.beraternummer,"
            " mandantennummer = excluded.mandantennummer,"
            " wirtschaftsjahr_beginn = excluded.wirtschaftsjahr_beginn,"
            " sachkontenlaenge = excluded.sachkontenlaenge,"
            " kontenrahmen = excluded.kontenrahmen,"
            " waehrung = excluded.waehrung,"
            " updated_at = excluded.updated_at",
            (
                project_id, str(fields["beraternummer"]), str(fields["mandantennummer"]),
                str(fields["wirtschaftsjahr_beginn"]), int(fields["sachkontenlaenge"]),
                str(fields["kontenrahmen"]), str(fields["waehrung"]), _now(),
            ),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def load(project_id: str) -> DatevProfile:
    conn = connect(db_path())
    try:
        row = conn.execute(
            "SELECT beraternummer, mandantennummer, wirtschaftsjahr_beginn,"
            " sachkontenlaenge, kontenrahmen, waehrung FROM datev_profile"
            " WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise ProfileIncompleteError(
            "Für diesen Mandanten sind noch keine DATEV-Einstellungen hinterlegt. "
            "Bitte Beraternummer, Mandantennummer, Beginn des Wirtschaftsjahres, "
            "Sachkontenlänge und Kontenrahmen eintragen."
        )
    fields = {
        "beraternummer": row[0], "mandantennummer": row[1],
        "wirtschaftsjahr_beginn": row[2], "sachkontenlaenge": row[3],
        "kontenrahmen": row[4], "waehrung": row[5],
    }
    # Validated on the way out as well as in: a row written before a rule
    # existed must not become the one export that silently bounces.
    _validate(fields)
    return DatevProfile(project_id=project_id, **fields)
