"""
learning_store.py

Local-only persistence for future template learning and feedback loops.
No cloud. SQLite only.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime
from typing import Any

QUERY_TRACE_DDL = """
CREATE TABLE IF NOT EXISTS local_query_traces (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL,
    file_path         TEXT NOT NULL DEFAULT '',
    file_name         TEXT NOT NULL DEFAULT '',
    question          TEXT NOT NULL DEFAULT '',
    source_mode       TEXT NOT NULL DEFAULT '',
    selected_sheet    TEXT NOT NULL DEFAULT '',
    result_count      INTEGER DEFAULT 0,
    sql_preview       TEXT NOT NULL DEFAULT '',
    matched_cells_json TEXT NOT NULL DEFAULT '[]',
    matched_labels_json TEXT NOT NULL DEFAULT '[]'
);
"""

LABEL_CORRECTIONS_DDL = """
CREATE TABLE IF NOT EXISTS local_label_corrections (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    file_scope        TEXT NOT NULL DEFAULT '',
    sheet_name        TEXT NOT NULL DEFAULT '',
    raw_label         TEXT NOT NULL DEFAULT '',
    canonical_label   TEXT NOT NULL DEFAULT '',
    confidence        REAL DEFAULT 1.0,
    note              TEXT NOT NULL DEFAULT '',
    UNIQUE(file_scope, sheet_name, raw_label)
);
"""

TEMPLATE_MAPPINGS_DDL = """
CREATE TABLE IF NOT EXISTS local_template_mappings (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    template_key      TEXT NOT NULL,
    mapping_kind      TEXT NOT NULL DEFAULT '',
    source_value      TEXT NOT NULL DEFAULT '',
    target_value      TEXT NOT NULL DEFAULT '',
    confidence        REAL DEFAULT 1.0,
    note              TEXT NOT NULL DEFAULT '',
    UNIQUE(template_key, mapping_kind, source_value)
);
"""


def ensure_learning_tables(conn: sqlite3.Connection) -> None:
    """Ensure local learning/trace tables exist."""
    conn.execute(QUERY_TRACE_DDL)
    conn.execute(LABEL_CORRECTIONS_DDL)
    conn.execute(TEMPLATE_MAPPINGS_DDL)


def record_query_trace(
    conn: sqlite3.Connection,
    *,
    file_path: str,
    file_name: str,
    question: str,
    source_mode: str,
    selected_sheet: str,
    result_count: int,
    sql_preview: str,
    matched_cells: list[str],
    matched_labels: list[str],
) -> None:
    """Persist one local query trace for later offline learning."""
    conn.execute(
        """
        INSERT INTO local_query_traces (
            created_at, file_path, file_name, question, source_mode, selected_sheet,
            result_count, sql_preview, matched_cells_json, matched_labels_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.utcnow().isoformat(timespec="seconds"),
            file_path,
            file_name,
            question,
            source_mode,
            selected_sheet,
            int(result_count or 0),
            sql_preview[:4000],
            json.dumps(matched_cells, ensure_ascii=False),
            json.dumps(matched_labels, ensure_ascii=False),
        ),
    )
    conn.commit()


def _normalize_mapping_text(value: Any) -> str:
    """Normalize text keys for local mapping lookup and persistence."""
    text = str(value or "").strip().casefold()
    text = re.sub(r"\s+", " ", text)
    return text


def build_template_key(sheet_name: str, raw_headers: list[str] | str) -> str:
    """Build a stable template key from one sheet's structural identity."""
    headers = raw_headers
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except json.JSONDecodeError:
            headers = [headers]

    normalized_headers = [
        _normalize_mapping_text(header)
        for header in (headers or [])
        if _normalize_mapping_text(header)
    ]
    payload = {
        "sheet_name": _normalize_mapping_text(sheet_name),
        "headers": normalized_headers[:80],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(encoded.encode("utf-8")).hexdigest()


def upsert_label_correction(
    conn: sqlite3.Connection,
    *,
    file_scope: str,
    sheet_name: str,
    raw_label: str,
    canonical_label: str,
    confidence: float = 0.6,
    note: str = "",
) -> None:
    """Store or update one workbook-specific label correction."""
    raw_label = str(raw_label or "").strip()
    canonical_label = str(canonical_label or "").strip()
    if not raw_label or not canonical_label:
        return

    timestamp = datetime.utcnow().isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO local_label_corrections (
            created_at, updated_at, file_scope, sheet_name, raw_label, canonical_label, confidence, note
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_scope, sheet_name, raw_label) DO UPDATE SET
            updated_at = excluded.updated_at,
            canonical_label = excluded.canonical_label,
            confidence = MAX(local_label_corrections.confidence, excluded.confidence),
            note = excluded.note
        """,
        (
            timestamp,
            timestamp,
            str(file_scope or "").strip(),
            str(sheet_name or "").strip(),
            raw_label,
            canonical_label,
            float(confidence or 0.0),
            str(note or "").strip(),
        ),
    )


def upsert_template_mapping(
    conn: sqlite3.Connection,
    *,
    template_key: str,
    mapping_kind: str,
    source_value: str,
    target_value: str,
    confidence: float = 0.55,
    note: str = "",
) -> None:
    """Store or update one reusable template mapping."""
    template_key = str(template_key or "").strip()
    mapping_kind = str(mapping_kind or "").strip()
    source_value = str(source_value or "").strip()
    target_value = str(target_value or "").strip()
    if not template_key or not mapping_kind or not source_value or not target_value:
        return

    timestamp = datetime.utcnow().isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO local_template_mappings (
            created_at, updated_at, template_key, mapping_kind, source_value, target_value, confidence, note
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(template_key, mapping_kind, source_value) DO UPDATE SET
            updated_at = excluded.updated_at,
            target_value = excluded.target_value,
            confidence = MAX(local_template_mappings.confidence, excluded.confidence),
            note = excluded.note
        """,
        (
            timestamp,
            timestamp,
            template_key,
            mapping_kind,
            source_value,
            target_value,
            float(confidence or 0.0),
            str(note or "").strip(),
        ),
    )


def get_label_corrections(
    conn: sqlite3.Connection,
    *,
    file_scope: str,
    sheet_name: str,
) -> dict[str, str]:
    """Return workbook-specific label corrections keyed by normalized raw label."""
    rows = conn.execute(
        """
        SELECT raw_label, canonical_label
        FROM local_label_corrections
        WHERE file_scope = ? AND sheet_name = ?
        """,
        (str(file_scope or "").strip(), str(sheet_name or "").strip()),
    ).fetchall()
    return {
        _normalize_mapping_text(row[0]): str(row[1] or "").strip()
        for row in rows
        if str(row[0] or "").strip() and str(row[1] or "").strip()
    }


def get_template_mappings(
    conn: sqlite3.Connection,
    *,
    template_key: str,
    mapping_kind: str,
) -> dict[str, str]:
    """Return reusable template mappings keyed by normalized source value."""
    rows = conn.execute(
        """
        SELECT source_value, target_value
        FROM local_template_mappings
        WHERE template_key = ? AND mapping_kind = ?
        """,
        (str(template_key or "").strip(), str(mapping_kind or "").strip()),
    ).fetchall()
    return {
        _normalize_mapping_text(row[0]): str(row[1] or "").strip()
        for row in rows
        if str(row[0] or "").strip() and str(row[1] or "").strip()
    }


def promote_successful_fact_rows(
    conn: sqlite3.Connection,
    *,
    file_scope: str,
    sheet_name: str,
    template_key: str,
    rows: list[dict[str, Any]],
    note: str = "Automatisch aus erfolgreicher deterministischer Abfrage",
) -> None:
    """Promote successful fact hits into exact and reusable local mappings."""
    changed = False
    for row in rows:
        raw_label = str(row.get("label_text", "") or "").strip()
        header_text = str(row.get("header_text", "") or "").strip()
        canonical_label = str(row.get("canonical_label_base", "") or row.get("canonical_label", "") or "").strip()
        label_normalized = str(row.get("label_normalized", "") or "").strip()
        if not raw_label:
            continue
        if not canonical_label:
            canonical_label = label_normalized or _normalize_mapping_text(raw_label)
        if not canonical_label:
            continue

        upsert_label_correction(
            conn,
            file_scope=file_scope,
            sheet_name=sheet_name,
            raw_label=raw_label,
            canonical_label=canonical_label,
            confidence=0.65,
            note=note,
        )
        upsert_template_mapping(
            conn,
            template_key=template_key,
            mapping_kind="label_to_canonical",
            source_value=raw_label,
            target_value=canonical_label,
            confidence=0.55,
            note=note,
        )
        if header_text:
            upsert_template_mapping(
                conn,
                template_key=template_key,
                mapping_kind="fact_signature",
                source_value=f"{raw_label} || {header_text}",
                target_value=canonical_label,
                confidence=0.6,
                note=note,
            )
        changed = True

    if changed:
        conn.commit()


def extract_trace_values(rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Extract a compact list of matched cells and labels from result rows."""
    cells: list[str] = []
    labels: list[str] = []
    for row in rows:
        cell_ref = str(row.get("source_cell_ref", "") or "").strip()
        label = str(row.get("label_text", "") or "").strip()
        if cell_ref and cell_ref not in cells:
            cells.append(cell_ref)
        if label and label not in labels:
            labels.append(label)
    return cells[:20], labels[:20]
