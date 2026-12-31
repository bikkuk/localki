"""OCR results in the central DB, scoped to one Mandant.

db_path() is a function, not a module constant, because settings.central_db_path
is resolved once at construction: a test that rebases RAG_APP_HOME would still
write into the production store, and the fast-suite guard would catch it (it
already caught exactly this during 5.2).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from app.core.central_db import connect
from app.core.config import settings
from app.ocr.fields import BelegField

logger = logging.getLogger(__name__)


def db_path() -> Path:
    return Path(settings.central_db_path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save_document(
    project_id: str,
    document_id: str,
    source_path: str,
    pages: list,
    found: list[BelegField],
) -> None:
    """Replace whatever was stored for this document. Re-ingest is idempotent."""
    conn = connect(db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM ocr_pages WHERE project_id = ? AND document_id = ?",
            (project_id, document_id),
        )
        conn.execute(
            "DELETE FROM ocr_fields WHERE project_id = ? AND document_id = ?",
            (project_id, document_id),
        )
        now = _now()
        for page in pages:
            conn.execute(
                "INSERT INTO ocr_pages (document_id, project_id, page_no, width, height,"
                " text, tables_json, mean_confidence, source_path, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document_id, project_id, page.page_no, page.width, page.height,
                    page.text,
                    json.dumps([{"cells": t.cells, "boxes": t.cell_boxes,
                                 "header_row": t.header_row} for t in page.tables]),
                    float(page.mean_confidence), source_path, now,
                ),
            )
        for field in found:
            conn.execute(
                "INSERT INTO ocr_fields (document_id, project_id, name, value_text,"
                " value_num, page_no, bbox_json, confidence, rule, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document_id, project_id, field.name, field.value_text,
                    field.value_num, field.page_no, json.dumps(list(field.bbox)),
                    float(field.confidence), field.rule, now,
                ),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def read_fields(project_id: str, document_id: str) -> list[dict]:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT name, value_text, value_num, page_no, bbox_json, confidence, rule"
            " FROM ocr_fields WHERE project_id = ? AND document_id = ? ORDER BY id",
            (project_id, document_id),
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "name": row[0],
            "value_text": row[1],
            "value_num": row[2],
            "page_no": row[3],
            "bbox": json.loads(row[4]),
            "confidence": row[5],
            "rule": row[6],
        }
        for row in rows
    ]


def list_documents(project_id: str) -> list[str]:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT DISTINCT document_id FROM ocr_pages WHERE project_id = ? ORDER BY document_id",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    return [row[0] for row in rows]


def source_path(project_id: str, document_id: str) -> str:
    conn = connect(db_path())
    try:
        row = conn.execute(
            "SELECT source_path FROM ocr_pages WHERE project_id = ? AND document_id = ?"
            " ORDER BY page_no LIMIT 1",
            (project_id, document_id),
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else ""
