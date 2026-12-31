"""SQLite-backed session store for chat history.

Database: <settings.app_home>/sessions.db (resolved at call time — 2.6)
Uses only stdlib sqlite3 — no ORM.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

UTC = timezone.utc


def _db_path() -> Path:
    # Resolved from app settings at call time (trust repair 2.6).
    from app.core.config import settings

    return Path(settings.app_home) / "sessions.db"


def _connect() -> sqlite3.Connection:
    db_path = _db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            title TEXT,
            messages TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id);
    """)
    conn.commit()


def new_session(project_id: str) -> str:
    """Create a new empty session and return its session_id."""
    session_id = str(uuid.uuid4())
    now = datetime.now(UTC).isoformat()
    with _connect() as conn:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO sessions (id, project_id, created_at, updated_at, title, messages)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, project_id, now, now, "", "[]"),
        )
    return session_id


def load_session(session_id: str) -> dict | None:
    """Load a session by its exact session_id."""
    with _connect() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT * FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "title": row["title"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "messages": json.loads(row["messages"]),
    }


def save_session(session_id: str, project_id: str, messages: list) -> None:
    now = datetime.now(UTC).isoformat()
    title = ""
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "user" and msg.get("content"):
            title = str(msg["content"])[:50]
            break
    messages_json = json.dumps(messages, ensure_ascii=False)
    with _connect() as conn:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO sessions (id, project_id, created_at, updated_at, title, messages)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                updated_at = excluded.updated_at,
                title = excluded.title,
                messages = excluded.messages
            """,
            (session_id, project_id, now, now, title, messages_json),
        )


def load_last_session(project_id: str) -> dict | None:
    with _connect() as conn:
        _ensure_schema(conn)
        row = conn.execute(
            "SELECT * FROM sessions WHERE project_id = ? ORDER BY updated_at DESC LIMIT 1",
            (project_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "title": row["title"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "messages": json.loads(row["messages"]),
    }


def list_sessions(project_id: str) -> list[dict]:
    with _connect() as conn:
        _ensure_schema(conn)
        rows = conn.execute(
            "SELECT id, title, created_at, updated_at, messages FROM sessions "
            "WHERE project_id = ? ORDER BY updated_at DESC",
            (project_id,),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "title": row["title"] or "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "message_count": len(json.loads(row["messages"])),
        }
        for row in rows
    ]


def delete_session(session_id: str) -> None:
    with _connect() as conn:
        _ensure_schema(conn)
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
