"""What was exported, when, and how much was left out — append-only.

5.10's GoBD trail for an outgoing Buchungsstapel starts here rather than being
retrofitted later: "which file did that Konto leave in, and what did we refuse
to export that day" is a question she may be asked years afterwards, and it has
no answer unless it was written down at the time.

``db_path()`` is a function for the same reason it is one in ``learn/store.py``
— a test that rebases only ``RAG_APP_HOME`` would otherwise write production.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from app.core.central_db import connect
from app.core.config import settings


def db_path() -> Path:
    return Path(settings.central_db_path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_export(project_id: str, file_name: str, belegart: str, datum_von: str,
                  datum_bis: str, zeilen: int, ausgeschlossen: int) -> int:
    conn = connect(db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "INSERT INTO datev_exports (project_id, file_name, belegart, datum_von,"
            " datum_bis, zeilen, ausgeschlossen, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, file_name, belegart, datum_von, datum_bis,
             int(zeilen), int(ausgeschlossen), _now()),
        )
        conn.execute("COMMIT")
        return int(cursor.lastrowid)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def list_exports(project_id: str) -> list[dict]:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT id, file_name, belegart, datum_von, datum_bis, zeilen,"
            " ausgeschlossen, created_at FROM datev_exports WHERE project_id = ?"
            " ORDER BY created_at DESC, id DESC",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    return [
        {"id": r[0], "file_name": r[1], "belegart": r[2], "datum_von": r[3],
         "datum_bis": r[4], "zeilen": r[5], "ausgeschlossen": r[6], "created_at": r[7]}
        for r in rows
    ]
