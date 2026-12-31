"""Transcripts and minute items in the central DB, scoped to one Mandant.

``db_path()`` is a function, not a module constant, for the reason 5.3
records: ``settings.central_db_path`` is resolved once at construction, so a
test that rebases ``RAG_APP_HOME`` alone would still write into the
production store — and the fast-suite guard would catch it, as it already
caught exactly this during 5.2.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from app.audio.minutes import MinuteItem
from app.audio.transcribe import Segment, Transcript
from app.core.central_db import connect
from app.core.config import settings

logger = logging.getLogger(__name__)


def db_path() -> Path:
    return Path(settings.central_db_path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save_document(
    project_id: str,
    document_id: str,
    source_path: str,
    transcript: Transcript,
    items: list[MinuteItem],
) -> None:
    """Replace whatever was stored for this recording. Re-ingest is idempotent."""
    conn = connect(db_path())
    try:
        conn.execute("BEGIN IMMEDIATE")
        for table in ("audio_media", "audio_segments", "audio_items"):
            conn.execute(
                f"DELETE FROM {table} WHERE project_id = ? AND document_id = ?",
                (project_id, document_id),
            )
        now = _now()
        conn.execute(
            "INSERT INTO audio_media (document_id, project_id, source_path, language,"
            " language_probability, duration_s, model_name, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                document_id, project_id, source_path, transcript.language,
                float(transcript.language_probability), float(transcript.duration),
                transcript.model_name, now,
            ),
        )
        for segment in transcript.segments:
            conn.execute(
                "INSERT INTO audio_segments (document_id, project_id, seq, start_s,"
                " end_s, text, avg_logprob, no_speech_prob, confidence, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document_id, project_id, segment.seq, float(segment.start),
                    float(segment.end), segment.text, float(segment.avg_logprob),
                    float(segment.no_speech_prob), float(segment.confidence), now,
                ),
            )
        for item in items:
            conn.execute(
                "INSERT INTO audio_items (document_id, project_id, kind, quote,"
                " start_s, end_s, seq, owner, rule, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    document_id, project_id, item.kind, item.quote, float(item.start),
                    float(item.end), int(item.seq), item.owner, item.rule, now,
                ),
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def read_segments(project_id: str, document_id: str) -> list[Segment]:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT seq, start_s, end_s, text, avg_logprob, no_speech_prob"
            " FROM audio_segments WHERE project_id = ? AND document_id = ? ORDER BY seq",
            (project_id, document_id),
        ).fetchall()
    finally:
        conn.close()
    return [
        Segment(seq=r[0], start=r[1], end=r[2], text=r[3], avg_logprob=r[4], no_speech_prob=r[5])
        for r in rows
    ]


def read_items(project_id: str, document_id: str) -> list[MinuteItem]:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT kind, quote, start_s, end_s, seq, owner, rule"
            " FROM audio_items WHERE project_id = ? AND document_id = ? ORDER BY start_s, id",
            (project_id, document_id),
        ).fetchall()
    finally:
        conn.close()
    return [
        MinuteItem(kind=r[0], quote=r[1], start=r[2], end=r[3], seq=r[4], owner=r[5], rule=r[6])
        for r in rows
    ]


def media_info(project_id: str, document_id: str) -> dict:
    conn = connect(db_path())
    try:
        row = conn.execute(
            "SELECT source_path, language, language_probability, duration_s, model_name"
            " FROM audio_media WHERE project_id = ? AND document_id = ?",
            (project_id, document_id),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return {}
    return {
        "source_path": row[0],
        "language": row[1],
        "language_probability": row[2],
        "duration_s": row[3],
        "model_name": row[4],
    }


def list_documents(project_id: str) -> list[str]:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT document_id FROM audio_media WHERE project_id = ? ORDER BY document_id",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    return [row[0] for row in rows]
