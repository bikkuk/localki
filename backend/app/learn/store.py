"""Learned rows in the central DB, scoped to one Mandant.

``db_path()`` is a function, not a module constant, for the reason 5.3
records and 5.2 was caught by: ``settings.central_db_path`` is resolved once
at construction, so a test that rebases ``RAG_APP_HOME`` alone would still
write into the production store.

Nothing here deletes (D10). A preference is deactivated; an observation is
never rewritten — a proposal made in March has to stay reconstructable in a
later year (§5.10 GoBD, §5.11 retention).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from app.core.central_db import connect
from app.core.config import settings

logger = logging.getLogger(__name__)


def db_path() -> Path:
    return Path(settings.central_db_path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- observations ---------------------------------------------------------

def insert_observation(
    project_id: str,
    scope: str,
    key_raw: str,
    key_norm: str,
    norm_version: int,
    value: str,
    source_kind: str,
    source_ref: str,
    *,
    batch_id: str = "",
    observed_at: str = "",
) -> int:
    conn = connect(db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = _now()
        cursor = conn.execute(
            "INSERT INTO learned_observations (project_id, scope, key_raw, key_norm,"
            " norm_version, value, source_kind, source_ref, batch_id, observed_at,"
            " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id, scope, key_raw, key_norm, int(norm_version), value,
                source_kind, source_ref, batch_id, observed_at or now, now,
            ),
        )
        conn.execute("COMMIT")
        return int(cursor.lastrowid)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def read_observations(project_id: str, scope: str, key_norm: str) -> list[dict]:
    """Every observation behind one key, oldest first. The aggregate is patterns' job."""
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT key_raw, key_norm, norm_version, value, source_kind, source_ref,"
            " batch_id, observed_at FROM learned_observations"
            " WHERE project_id = ? AND scope = ? AND key_norm = ?"
            " ORDER BY observed_at, id",
            (project_id, scope, key_norm),
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "key_raw": r[0], "key_norm": r[1], "norm_version": r[2], "value": r[3],
            "source_kind": r[4], "source_ref": r[5], "batch_id": r[6], "observed_at": r[7],
        }
        for r in rows
    ]


def count_observations(project_id: str, scope: str = "") -> int:
    conn = connect(db_path())
    try:
        if scope:
            row = conn.execute(
                "SELECT COUNT(*) FROM learned_observations WHERE project_id = ? AND scope = ?",
                (project_id, scope),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM learned_observations WHERE project_id = ?",
                (project_id,),
            ).fetchone()
    finally:
        conn.close()
    return int(row[0]) if row else 0


def distinct_norm_versions(project_id: str, scope: str) -> list[int]:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT DISTINCT norm_version FROM learned_observations"
            " WHERE project_id = ? AND scope = ? ORDER BY norm_version",
            (project_id, scope),
        ).fetchall()
    finally:
        conn.close()
    return [int(r[0]) for r in rows]


# --- preferences ----------------------------------------------------------

def insert_preference(
    project_id: str,
    text_de: str,
    applies_when: str,
    source_ref: str,
    priority: int,
) -> int:
    conn = connect(db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "INSERT INTO learned_preferences (project_id, text_de, applies_when,"
            " source_ref, priority, active, created_at, deactivated_at)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, '')",
            (project_id, text_de, applies_when, source_ref, int(priority), _now()),
        )
        conn.execute("COMMIT")
        return int(cursor.lastrowid)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def read_preferences(project_id: str, *, active_only: bool = True) -> list[dict]:
    sql = (
        "SELECT id, text_de, applies_when, source_ref, priority, active, created_at,"
        " deactivated_at FROM learned_preferences WHERE project_id = ?"
    )
    if active_only:
        sql += " AND active = 1"
    sql += " ORDER BY priority DESC, created_at DESC, id DESC"
    conn = connect(db_path())
    try:
        rows = conn.execute(sql, (project_id,)).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r[0], "text_de": r[1], "applies_when": r[2], "source_ref": r[3],
            "priority": r[4], "active": bool(r[5]), "created_at": r[6],
            "deactivated_at": r[7],
        }
        for r in rows
    ]


def deactivate_preference(project_id: str, preference_id: int) -> bool:
    """Flip ``active`` — never a DELETE (D10). Returns whether a row changed."""
    conn = connect(db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE learned_preferences SET active = 0, deactivated_at = ?"
            " WHERE project_id = ? AND id = ? AND active = 1",
            (_now(), project_id, int(preference_id)),
        )
        conn.execute("COMMIT")
        return cursor.rowcount > 0
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
