"""Figure metadata store — figures table in sessions.db.

Tracks every extracted figure: its project, document, disk path,
page number, section heading, and any OCR text captured during ingest.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

UTC = timezone.utc


def _default_db_path() -> Path:
    # Resolved from app settings at call time (trust repair 2.6); shares
    # sessions.db with the session store.
    from app.core.config import settings

    return Path(settings.app_home) / "sessions.db"


def _conn(db_path: Path | None = None):
    resolved = Path(db_path) if db_path is not None else _default_db_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved))
    conn.row_factory = sqlite3.Row
    return conn


def init_figures_table(db_path: Path | None = None) -> None:
    with _conn(db_path) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS figures (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id      TEXT NOT NULL,
                document_id     TEXT NOT NULL,
                figure_path     TEXT NOT NULL,
                page_number     INTEGER DEFAULT -1,
                section_heading TEXT DEFAULT '',
                ocr_text        TEXT DEFAULT '',
                created_at      TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fig_doc ON figures (project_id, document_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fig_sec ON figures (project_id, section_heading)"
        )
        conn.commit()


def save_figure(
    project_id: str,
    document_id: str,
    figure_path: str,
    page_number: int = -1,
    section_heading: str = "",
    ocr_text: str = "",
    db_path: Path | None = None,
) -> int:
    with _conn(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO figures
               (project_id, document_id, figure_path, page_number,
                section_heading, ocr_text, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (
                project_id, document_id, figure_path, page_number,
                section_heading, ocr_text,
                datetime.now(UTC).isoformat(),
            ),
        )
        conn.commit()
        return cur.lastrowid


def get_figures_for_section(
    project_id: str, section_heading: str, db_path: Path | None = None
) -> list[dict]:
    with _conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM figures WHERE project_id=? AND section_heading=? ORDER BY page_number, id",
            (project_id, section_heading),
        ).fetchall()
        return [dict(r) for r in rows]


def list_figures_for_document(
    project_id: str, document_id: str, db_path: Path | None = None
) -> list[dict]:
    with _conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM figures WHERE project_id=? AND document_id=? ORDER BY page_number, id",
            (project_id, document_id),
        ).fetchall()
        return [dict(r) for r in rows]
