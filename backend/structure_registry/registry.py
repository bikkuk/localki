"""
Structure Registry — SQLite + sqlite-vec storage.
Blueprint §11.5, §22.1 C-1, §24.2 Step 4.
NO ChromaDB — ADR-REGISTRY-001 is final.

Tables
------
structure_templates   — full template metadata + skeleton text
template_embeddings   — sqlite-vec vec0 virtual table (nomic-embed-text 768-dim)
file_template_map     — SHA-256 hash → template_id cache (Blueprint §11.1 Step 1)
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import sqlite_vec

from .models import StructureTemplate, SheetTemplate

UTC = timezone.utc

# nomic-embed-text produces 768-dimensional embeddings
_EMBEDDING_DIM = 768


def _default_db() -> Path:
    # Resolved from app settings at call time (trust repair 2.6): a backend
    # running with a redirected RAG_APP_HOME keeps its registry there too.
    from app.core.config import settings

    return Path(settings.app_home) / "structure_registry.db"


# ---------------------------------------------------------------------------
# Connection factory
# ---------------------------------------------------------------------------

def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


# ---------------------------------------------------------------------------
# init_registry — Blueprint §24.2 Step 4 gate: C-1 confirmed
# ---------------------------------------------------------------------------

def init_registry(db_path: Optional[Path] = None) -> None:
    """Create all tables if they don't exist. Safe to call on every startup."""
    path = db_path or _default_db()
    conn = _connect(path)
    try:
        # structure_templates: all metadata except the embedding vector
        conn.execute("""
            CREATE TABLE IF NOT EXISTS structure_templates (
                id                      TEXT    PRIMARY KEY,
                sheet_templates_json    TEXT    NOT NULL DEFAULT '[]',
                confidence_on_creation  REAL    NOT NULL DEFAULT 0.0,
                times_matched           INTEGER NOT NULL DEFAULT 0,
                times_corrected         INTEGER NOT NULL DEFAULT 0,
                source_hint             TEXT,
                skeleton_text_full      TEXT    NOT NULL DEFAULT '',
                skeleton_text_llm       TEXT    NOT NULL DEFAULT '',
                was_auto_matched        INTEGER NOT NULL DEFAULT 0,
                match_score_on_last_use REAL,
                created_at              TEXT    NOT NULL
            )
        """)

        # template_embeddings: sqlite-vec virtual table (C-1 — NOT ChromaDB)
        conn.execute(f"""
            CREATE VIRTUAL TABLE IF NOT EXISTS template_embeddings
            USING vec0(
                template_id TEXT PRIMARY KEY,
                embedding   float[{_EMBEDDING_DIM}]
            )
        """)

        # file_template_map: SHA-256 → template_id cache (Blueprint §11.1 Step 1)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS file_template_map (
                file_hash        TEXT    PRIMARY KEY,
                template_id      TEXT    NOT NULL,
                match_score      REAL,
                was_auto_matched INTEGER NOT NULL DEFAULT 0,
                ingested_at      TEXT    NOT NULL
            )
        """)

        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# save_template
# ---------------------------------------------------------------------------

def save_template(
    template: StructureTemplate,
    embedding: list[float],
    db_path: Optional[Path] = None,
) -> str:
    """
    Persist template metadata and its embedding vector.
    Uses INSERT OR REPLACE so re-saving an existing ID updates in place.
    Returns template.id.

    embedding — the nomic-embed-text vector of template.skeleton_text_llm.
    Must be exactly _EMBEDDING_DIM dimensions.
    """
    if len(embedding) != _EMBEDDING_DIM:
        raise ValueError(
            f"Embedding dimension mismatch: expected {_EMBEDDING_DIM}, got {len(embedding)}"
        )

    path = db_path or _default_db()
    now = datetime.now(UTC).isoformat()
    sheet_json = json.dumps([s.model_dump() for s in template.sheet_templates])

    conn = _connect(path)
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO structure_templates
                (id, sheet_templates_json, confidence_on_creation,
                 times_matched, times_corrected, source_hint,
                 skeleton_text_full, skeleton_text_llm,
                 was_auto_matched, match_score_on_last_use, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                template.id,
                sheet_json,
                template.confidence_on_creation,
                template.times_matched,
                template.times_corrected,
                template.source_hint,
                template.skeleton_text_full,
                template.skeleton_text_llm,
                int(template.was_auto_matched),
                template.match_score_on_last_use,
                now,
            ),
        )

        # vec0 does not support INSERT OR REPLACE — delete then insert
        conn.execute(
            "DELETE FROM template_embeddings WHERE template_id = ?",
            (template.id,),
        )
        conn.execute(
            "INSERT INTO template_embeddings (template_id, embedding) VALUES (?, ?)",
            (template.id, sqlite_vec.serialize_float32(embedding)),
        )

        conn.commit()
    finally:
        conn.close()

    return template.id


# ---------------------------------------------------------------------------
# get_template
# ---------------------------------------------------------------------------

def get_template(
    template_id: str,
    db_path: Optional[Path] = None,
) -> Optional[StructureTemplate]:
    """Return template by ID, or None if not found."""
    path = db_path or _default_db()
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT * FROM structure_templates WHERE id = ?",
            (template_id,),
        ).fetchone()
    finally:
        conn.close()

    return _row_to_template(row) if row else None


# ---------------------------------------------------------------------------
# list_templates
# ---------------------------------------------------------------------------

def list_templates(db_path: Optional[Path] = None) -> list[StructureTemplate]:
    """Return all templates, newest first."""
    path = db_path or _default_db()
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM structure_templates ORDER BY created_at DESC"
        ).fetchall()
    finally:
        conn.close()

    return [_row_to_template(r) for r in rows]


# ---------------------------------------------------------------------------
# find_similar
# ---------------------------------------------------------------------------

def find_similar(
    embedding: list[float],
    top_k: int = 5,
    db_path: Optional[Path] = None,
) -> list[tuple[str, float]]:
    """
    Return [(template_id, distance), ...] for the top_k nearest templates.
    Uses L2 distance (lower = more similar).
    Returns [] if the registry is empty or on any error.
    """
    path = db_path or _default_db()
    try:
        conn = _connect(path)
        try:
            rows = conn.execute(
                """
                SELECT template_id, distance
                FROM   template_embeddings
                WHERE  embedding MATCH ? AND k = ?
                ORDER  BY distance
                LIMIT  ?
                """,
                (sqlite_vec.serialize_float32(embedding), top_k, top_k),
            ).fetchall()
        finally:
            conn.close()
        return [(row["template_id"], row["distance"]) for row in rows]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# update_template_stats — called after a successful match (Blueprint §11.3)
# ---------------------------------------------------------------------------

def update_template_stats(
    template_id: str,
    match_score: float,
    was_auto_matched: bool,
    db_path: Optional[Path] = None,
) -> None:
    """Increment times_matched and store last match score. Never raises."""
    path = db_path or _default_db()
    try:
        conn = _connect(path)
        try:
            conn.execute(
                """
                UPDATE structure_templates
                SET    times_matched           = times_matched + 1,
                       match_score_on_last_use = ?,
                       was_auto_matched        = ?
                WHERE  id = ?
                """,
                (match_score, int(was_auto_matched), template_id),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# increment_times_corrected — Blueprint §22.6 G-2: 'Report bad import' action
# ---------------------------------------------------------------------------

def increment_times_corrected(
    template_id: str,
    db_path: Optional[Path] = None,
) -> None:
    """Increment times_corrected counter for a template. Never raises."""
    path = db_path or _default_db()
    try:
        conn = _connect(path)
        try:
            conn.execute(
                """
                UPDATE structure_templates
                SET    times_corrected = times_corrected + 1
                WHERE  id = ?
                """,
                (template_id,),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# file_template_map helpers — Blueprint §11.1, §11.5
# ---------------------------------------------------------------------------

def map_file_to_template(
    file_hash: str,
    template_id: str,
    match_score: float,
    was_auto_matched: bool,
    db_path: Optional[Path] = None,
) -> None:
    """Record a file-hash → template mapping. Overwrites on re-detect. Never raises."""
    path = db_path or _default_db()
    try:
        now = datetime.now(UTC).isoformat()
        conn = _connect(path)
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_template_map
                    (file_hash, template_id, match_score, was_auto_matched, ingested_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (file_hash, template_id, match_score, int(was_auto_matched), now),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def get_template_for_file(
    file_hash: str,
    db_path: Optional[Path] = None,
) -> Optional[str]:
    """
    Return the cached template_id for a file hash, or None if not cached.
    Used in Blueprint §11.1 Step 1 (hash-cache check before detection).
    """
    path = db_path or _default_db()
    try:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT template_id FROM file_template_map WHERE file_hash = ?",
                (file_hash,),
            ).fetchone()
        finally:
            conn.close()
        return row["template_id"] if row else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Internal helper
# ---------------------------------------------------------------------------

def _row_to_template(row: sqlite3.Row) -> StructureTemplate:
    sheets = [
        SheetTemplate(**s)
        for s in json.loads(row["sheet_templates_json"] or "[]")
    ]
    return StructureTemplate(
        id=row["id"],
        sheet_templates=sheets,
        confidence_on_creation=row["confidence_on_creation"],
        times_matched=row["times_matched"],
        times_corrected=row["times_corrected"],
        source_hint=row["source_hint"],
        skeleton_text_full=row["skeleton_text_full"] or "",
        skeleton_text_llm=row["skeleton_text_llm"] or "",
        was_auto_matched=bool(row["was_auto_matched"]),
        match_score_on_last_use=row["match_score_on_last_use"],
    )
