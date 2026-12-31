"""SQLite-backed learning store for conversation turns and correction rules.

Database: <settings.app_home>/learning.db (resolved at call time — 2.6)
Uses only stdlib sqlite3 — no ORM.

Tables:
  turns       — every completed query/answer pair (written after every query)
  corrections — extracted correction rules with optional embedding blobs (P3-4 S8)
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

UTC = timezone.utc


def _db_path() -> Path:
    # Resolved from app settings at call time (trust repair 2.6): a backend
    # running with a redirected RAG_APP_HOME keeps ALL its stores there.
    from app.core.config import settings

    return Path(settings.app_home) / "learning.db"


def _connect() -> sqlite3.Connection:
    db_path = _db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    """Create tables if they don't exist. Safe to call on every startup."""
    with _connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS turns (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT    NOT NULL,
                query      TEXT    NOT NULL,
                answer     TEXT    NOT NULL,
                mode       TEXT,
                ts         TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_turns_project ON turns(project_id);

            CREATE TABLE IF NOT EXISTS corrections (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id       TEXT    NOT NULL,
                wrong_answer     TEXT,
                correction_text  TEXT    NOT NULL,
                rule             TEXT,
                applies_when     TEXT,
                priority         INTEGER DEFAULT 1,
                embedding        BLOB,
                ts               TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_corrections_project ON corrections(project_id);
        """)
        conn.commit()


def write_turn(
    project_id: str,
    query: str,
    answer: str,
    mode: str | None = None,
) -> None:
    """Append a completed query/answer pair to the turns table. Never raises."""
    try:
        now = datetime.now(UTC).isoformat()
        with _connect() as conn:
            conn.execute(
                "INSERT INTO turns (project_id, query, answer, mode, ts) VALUES (?, ?, ?, ?, ?)",
                (project_id, query, answer, mode or "", now),
            )
    except Exception:
        pass


def insert_correction(
    project_id: str,
    wrong_answer: str,
    correction_text: str,
    rule: str,
    applies_when: str,
    priority: int = 1,
) -> None:
    """Insert an extracted correction rule into the corrections table. Never raises."""
    try:
        now = datetime.now(UTC).isoformat()
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO corrections
                    (project_id, wrong_answer, correction_text, rule, applies_when, priority, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (project_id, wrong_answer, correction_text, rule, applies_when, priority, now),
            )
    except Exception:
        pass


def list_corrections(project_id: str) -> list[dict]:
    """Return all extracted correction rules for a project, newest first."""
    try:
        with _connect() as conn:
            rows = conn.execute(
                """
                SELECT id, wrong_answer, correction_text, rule, applies_when, priority, ts
                FROM corrections
                WHERE project_id = ?
                ORDER BY ts DESC
                """,
                (project_id,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "wrong_answer": row["wrong_answer"] or "",
                "correction_text": row["correction_text"],
                "rule": row["rule"] or "",
                "applies_when": row["applies_when"] or "",
                "priority": row["priority"],
                "ts": row["ts"],
            }
            for row in rows
        ]
    except Exception:
        return []


def search_corrections(
    project_id: str,
    query: str,
    top_k: int = 2,
) -> list[dict]:
    """Return up to top_k corrections whose applies_when or rule overlaps query text.

    Stage 1: keyword search using LIKE. Embedding similarity wired in P3-4 S8.
    Returns [] if corrections table is empty or no match found.
    """
    try:
        tokens = [t for t in query.lower().split() if len(t) > 3]
        if not tokens:
            return []
        like_clauses = " OR ".join(
            "lower(applies_when) LIKE ? OR lower(rule) LIKE ?" for _ in tokens
        )
        params: list[str] = []
        for t in tokens:
            params += [f"%{t}%", f"%{t}%"]
        params += [project_id, top_k]
        sql = f"""
            SELECT rule, applies_when, priority, correction_text
            FROM corrections
            WHERE ({like_clauses}) AND project_id = ?
            ORDER BY priority DESC
            LIMIT ?
        """
        with _connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "rule": row["rule"] or "",
                "applies_when": row["applies_when"] or "",
                "priority": row["priority"],
                "correction_text": row["correction_text"],
            }
            for row in rows
        ]
    except Exception:
        return []
