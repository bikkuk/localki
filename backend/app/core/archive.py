"""5.11a — keep a copy of every file that is ingested, before ingesting it.

The defect this closes is not a missing feature; it is that **the index was the
only record**. Of 91 source paths in the live index, 35 no longer exist on
disk. The app read those files, embedded them, answered from them — and never
kept the bytes. Nothing downstream can recover them: a re-chunk or a re-index
reads the source, and the source is gone.

Three rules follow, and each is a decision rather than an implementation
detail:

* **The copy happens BEFORE the read.** A crash halfway through ingestion then
  leaves a complete archived file and an incomplete index, which is the
  recoverable direction. The other order is how the hole was dug.
* **A file that cannot be copied is not ingested.** Ingesting anyway trades a
  visible refusal for an invisible future loss, and this project's whole
  posture is that a refusal the user can read beats a silence she cannot.
* **Content-addressed, per Mandant.** The same bytes twice cost one copy; two
  Mandanten with the same bytes keep their own, because one Mandant's deletion
  must never reach into another's records.

Which of two versions of a document is *current* is deliberately NOT decided
here — that is 5.6, and it reads the same ``source_versions`` table this
writes. 5.11a's only claim is that neither of them is lost.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.core.central_db import connect
from app.core.config import settings

logger = logging.getLogger(__name__)

_CHUNK = 1024 * 1024


class ArchiveError(RuntimeError):
    """The copy could not be made, so the file must not be ingested."""


@dataclass(frozen=True)
class ArchivedSource:
    sha256: str
    vault_relpath: str
    byte_size: int
    original_filename: str
    dedupliziert: bool


def db_path() -> Path:
    return Path(settings.central_db_path)


def app_home() -> Path:
    return Path(settings.app_home)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash_file(path: Path) -> tuple[str, int]:
    """Streamed, because a 12 MB workbook is not the largest thing she owns."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _ids(project_id: str, sha256: str) -> tuple[str, str]:
    """Content-derived, so re-ingesting the same bytes lands on the same rows."""
    source_id = hashlib.sha256(f"{project_id}\x00{sha256}".encode()).hexdigest()[:32]
    return source_id, f"{source_id}-{sha256[:16]}"


def _relpath(project_id: str, sha256: str, suffix: str) -> str:
    # Forward slashes: this string is stored and compared, and a path written
    # on Windows has to still match when it is read anywhere else.
    return f"Mandanten/{project_id}/Archiv/{sha256[:2]}/{sha256}{suffix.lower()}"


def archive_source(project_id: str, path: Path,
                   original_filename: str = "") -> ArchivedSource:
    """Copy one file into the Mandant's archive and record it. Raises on failure."""
    path = Path(path)
    name = original_filename or path.name
    try:
        sha256, size = _hash_file(path)
    except OSError as exc:
        raise ArchiveError(
            f"„{name}“ konnte nicht gelesen werden und wurde deshalb nicht "
            f"eingelesen: {exc}"
        ) from exc

    relpath = _relpath(project_id, sha256, Path(name).suffix)
    ziel = app_home() / relpath

    if ziel.is_file() and ziel.stat().st_size == size:
        _record(project_id, sha256, name, size, relpath)
        return ArchivedSource(sha256, relpath, size, name, dedupliziert=True)

    # Copy to a neighbour first and rename into place: an interrupted copy then
    # leaves a .teil file rather than a short file that looks complete.
    vorlaeufig = ziel.with_suffix(ziel.suffix + ".teil")
    try:
        ziel.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, vorlaeufig)
        vorlaeufig.replace(ziel)
    except OSError as exc:
        vorlaeufig.unlink(missing_ok=True)
        raise ArchiveError(
            f"„{name}“ konnte nicht im Mandantenordner gesichert werden und "
            f"wurde deshalb NICHT eingelesen: {exc}"
        ) from exc

    _record(project_id, sha256, name, size, relpath)
    logger.info("Archiviert: %s (%s Bytes) -> %s", name, size, relpath)
    return ArchivedSource(sha256, relpath, size, name, dedupliziert=False)


def _record(project_id: str, sha256: str, name: str, size: int, relpath: str) -> None:
    source_id, version_id = _ids(project_id, sha256)
    conn = connect(db_path())
    try:
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO source_documents"
                " (source_id, client_id, doc_type, title, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (source_id, project_id, Path(name).suffix.lower().lstrip("."),
                 name, _now()),
            )
            conn.execute(
                "INSERT OR IGNORE INTO source_versions"
                " (source_version_id, source_id, sha256, original_filename,"
                "  media_type, byte_size, vault_relpath, created_at, active_state)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE')",
                (version_id, source_id, sha256, name,
                 Path(name).suffix.lower().lstrip(".") or "unbekannt",
                 size, relpath, _now()),
            )
    finally:
        conn.close()


def find_source(project_id: str, original_filename: str) -> ArchivedSource | None:
    """The archived copy of a file, by the name it arrived under. Newest first."""
    conn = connect(db_path())
    try:
        row = conn.execute(
            "SELECT v.sha256, v.vault_relpath, v.byte_size, v.original_filename"
            " FROM source_versions v JOIN source_documents d USING (source_id)"
            " WHERE d.client_id = ? AND v.original_filename = ?"
            " ORDER BY v.created_at DESC LIMIT 1",
            (project_id, original_filename),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return ArchivedSource(row[0], row[1], row[2], row[3], dedupliziert=True)
