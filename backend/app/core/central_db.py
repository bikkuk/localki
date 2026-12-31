"""Central LocalKI database: localki.sqlite3 + migration runner (Task 3.1, V3 10.4).

One ``localki.sqlite3`` (WAL) holds the central tables — sources, versions,
jobs, audit — and, since migration 2, the Spreadsheet Engine store, which
folds in from the legacy ``<data_dir>/spreadsheet/schema_store.db``.

Rules (V3 10.4):

* Central DDL happens exclusively here, versioned and checksummed per
  migration (``schema_migrations`` records version, name, checksum,
  applied timestamp and application build). Scattered runtime ``ALTER
  TABLE`` for central tables is prohibited from now on.
* An edited already-applied migration (checksum mismatch) and a database
  from a newer build (recorded version above this runner) are refused
  loudly — never guessed around.
* ``audit_events`` is append-only, enforced by triggers in the schema.

The engine's own tables (23 file-scoped tables + per-sheet data tables +
``ingest_versions``) live in the same file after fold-in but remain owned by
the engine's write paths: they are versioned per ingest via the 2.2
stage-then-swap machinery, not by this runner.

Fold-in is strictly explicit: ``run_migrations`` only touches a legacy store
whose path the caller passes (the backend lifespan passes the settings-derived
location). Without the argument migration 2 records itself as a no-op — so
test/standalone runs can never reach into a real store by accident.
"""

from __future__ import annotations

import hashlib
import inspect
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "MIGRATIONS",
    "Migration",
    "MigrationContext",
    "MigrationError",
    "MigrationIntegrityError",
    "MigrationReport",
    "MigrationVersionError",
    "connect",
    "migration_checksum",
    "record_audit_event",
    "run_migrations",
]

_MIN_SQLITE_VERSION = (3, 37, 0)  # STRICT tables


class MigrationError(RuntimeError):
    """Base class: the central store cannot be migrated safely."""


class MigrationIntegrityError(MigrationError):
    """Recorded migration history contradicts this build (tamper/edit)."""


class MigrationVersionError(MigrationError):
    """The database was written by a newer build than this runner knows."""


@dataclass
class MigrationContext:
    db_path: Path
    app_build: str
    legacy_engine_db: Path | None
    now_iso: Callable[[], str]


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    # apply() runs on an autocommit connection, owns its own BEGIN
    # IMMEDIATE..COMMIT and must record itself via _record() inside that
    # transaction. It may return a dict merged into the MigrationReport
    # ({"folded_tables": ..., "notes": [...]}).
    apply: Callable[[sqlite3.Connection, MigrationContext], dict[str, Any] | None]


@dataclass
class MigrationReport:
    schema_version: int = 0
    applied: list[str] = field(default_factory=list)
    folded_tables: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def migration_checksum(migration: Migration) -> str:
    """Checksum of the migration as written (sha256 over its apply source)."""
    source = inspect.getsource(migration.apply)
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open the central database the way the app should: FK on, autocommit off left to callers."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record(conn: sqlite3.Connection, migration: Migration, ctx: MigrationContext) -> None:
    conn.execute(
        "INSERT INTO schema_migrations (version, name, checksum, applied_at, app_build) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            migration.version,
            migration.name,
            migration_checksum(migration),
            ctx.now_iso(),
            ctx.app_build,
        ),
    )


# ---------------------------------------------------------------------------
# Migration 1 — central schema (V3 10.2/10.3: sources, versions, jobs, audit)
# ---------------------------------------------------------------------------

_CENTRAL_SCHEMA_STATEMENTS = (
    # SourceDocument: logical document across versions (V3 10.2). client_id
    # stays a plain column until the Client entity migration lands; SQLite
    # cannot add a FK later, so that migration recreates the table.
    """
    CREATE TABLE source_documents (
        source_id TEXT PRIMARY KEY,
        client_id TEXT,
        doc_type TEXT,
        title TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    # SourceVersion: immutable bytes + parser target (V3 10.3 fragment).
    """
    CREATE TABLE source_versions (
        source_version_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL REFERENCES source_documents(source_id),
        sha256 TEXT NOT NULL,
        original_filename TEXT NOT NULL,
        media_type TEXT NOT NULL,
        byte_size INTEGER NOT NULL CHECK (byte_size >= 0),
        vault_relpath TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        active_state TEXT NOT NULL
            CHECK (active_state IN ('STAGED','ACTIVE','SUPERSEDED','REJECTED')),
        UNIQUE (source_id, sha256)
    ) STRICT
    """,
    "CREATE INDEX ix_source_versions_source ON source_versions(source_id)",
    """
    CREATE INDEX ix_source_versions_active ON source_versions(source_id)
        WHERE active_state = 'ACTIVE'
    """,
    # IngestionJob: durable processing state (V3 10.3 fragment; states V3 12.1).
    """
    CREATE TABLE ingestion_jobs (
        job_id TEXT PRIMARY KEY,
        source_version_id TEXT NOT NULL
            REFERENCES source_versions(source_version_id),
        state TEXT NOT NULL,
        stage_checkpoint TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        lease_owner TEXT,
        lease_expires_at TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        progress_current INTEGER,
        progress_total INTEGER,
        error_code TEXT,
        error_detail_redacted TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX ix_ingestion_jobs_state ON ingestion_jobs(state)",
    "CREATE INDEX ix_ingestion_jobs_lease ON ingestion_jobs(lease_expires_at)",
    # AuditEvent: append-only operational/security event (V3 10.2).
    """
    CREATE TABLE audit_events (
        event_id INTEGER PRIMARY KEY,
        ts TEXT NOT NULL,
        actor TEXT NOT NULL,
        action TEXT NOT NULL,
        object_type TEXT NOT NULL,
        object_id TEXT,
        client_id TEXT,
        result TEXT NOT NULL,
        detail_redacted TEXT
    ) STRICT
    """,
    "CREATE INDEX ix_audit_events_ts ON audit_events(ts)",
    "CREATE INDEX ix_audit_events_action ON audit_events(action)",
    """
    CREATE TRIGGER trg_audit_events_no_update BEFORE UPDATE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, 'audit_events ist unveraenderlich (append-only)');
    END
    """,
    """
    CREATE TRIGGER trg_audit_events_no_delete BEFORE DELETE ON audit_events
    BEGIN
        SELECT RAISE(ABORT, 'audit_events ist unveraenderlich (append-only)');
    END
    """,
)


def _apply_central_schema(conn: sqlite3.Connection, ctx: MigrationContext) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in _CENTRAL_SCHEMA_STATEMENTS:
            conn.execute(statement)
        _record(conn, _MIGRATION_1, ctx)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# Migration 2 — fold the legacy engine store into localki.sqlite3
# ---------------------------------------------------------------------------

def _apply_engine_fold_in(
    conn: sqlite3.Connection, ctx: MigrationContext
) -> dict[str, Any]:
    legacy = Path(ctx.legacy_engine_db) if ctx.legacy_engine_db else None
    if legacy is None or not legacy.exists():
        note = (
            "kein Legacy-Engine-Store uebergeben"
            if legacy is None
            else f"kein Legacy-Engine-Store vorhanden ({legacy})"
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            _record(conn, _MIGRATION_2, ctx)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return {"folded_tables": {}, "notes": [note]}

    if legacy.resolve() == Path(ctx.db_path).resolve():
        raise MigrationError(
            "Fold-in abgebrochen: Legacy-Pfad und zentrale Datenbank sind dieselbe "
            f"Datei ({legacy}) - Konfiguration pruefen."
        )

    # Complete the legacy bytes (WAL checkpoint) and read its object DDL.
    legacy_conn = sqlite3.connect(str(legacy))
    try:
        legacy_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        marker = legacy_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'workbook_files'"
        ).fetchone()
        if marker is None:
            raise MigrationError(
                f"Fold-in abgebrochen: {legacy} sieht nicht wie ein Engine-Store aus "
                "(Tabelle workbook_files fehlt) - Datei manuell pruefen."
            )
        objects = legacy_conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 ELSE 2 END, name"
        ).fetchall()
    finally:
        legacy_conn.close()

    table_names = [name for (obj_type, name, _sql) in objects if obj_type == "table"]
    existing = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    collisions = sorted(existing.intersection(table_names))
    if collisions:
        raise MigrationError(
            "Fold-in abgebrochen: Tabellen existieren bereits in der zentralen "
            f"Datenbank: {', '.join(collisions)} - Stores nicht mischen."
        )

    # ATTACH must happen outside a transaction; the copy itself is one
    # BEGIN IMMEDIATE..COMMIT on the central database.
    conn.execute("ATTACH DATABASE ? AS legacy", (str(legacy),))
    folded: dict[str, int] = {}
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for _obj_type, _name, sql in objects:
                conn.execute(sql)
            for table in table_names:
                conn.execute(
                    f'INSERT INTO main."{table}" SELECT * FROM legacy."{table}"'
                )
            for table in table_names:
                copied = conn.execute(
                    f'SELECT COUNT(*) FROM main."{table}"'
                ).fetchone()[0]
                original = conn.execute(
                    f'SELECT COUNT(*) FROM legacy."{table}"'
                ).fetchone()[0]
                if copied != original:
                    raise MigrationError(
                        f"Fold-in abgebrochen: Zeilenzahl von {table} weicht ab "
                        f"(kopiert {copied}, original {original})."
                    )
                folded[table] = copied
            _record(conn, _MIGRATION_2, ctx)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("DETACH DATABASE legacy")

    # Copy is committed and verified: retire the legacy files. A failure here
    # leaves migration 2 recorded with the legacy file still present; the
    # post-check in run_migrations() refuses until that is resolved by hand.
    notes: list[str] = []
    backup = legacy.with_name(legacy.name + ".pre31.bak")
    legacy.rename(backup)
    notes.append(f"Legacy-Engine-Store gesichert als {backup.name}")
    for suffix in ("-wal", "-shm"):
        sidecar = legacy.with_name(legacy.name + suffix)
        if sidecar.exists():
            sidecar.rename(legacy.with_name(backup.name + suffix))
    leftovers = sorted(legacy.parent.glob(f"{legacy.name}.staging.v*"))
    if leftovers:
        notes.append(
            "Legacy-Staging-Dateien unveraendert belassen: "
            + ", ".join(item.name for item in leftovers)
        )
    return {"folded_tables": folded, "notes": notes}


# ---------------------------------------------------------------------------
# Migration 3 — OCR pages and fields (5.3)
# ---------------------------------------------------------------------------

_OCR_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS ocr_pages (
        id INTEGER PRIMARY KEY,
        document_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        page_no INTEGER NOT NULL,
        width INTEGER NOT NULL,
        height INTEGER NOT NULL,
        text TEXT NOT NULL,
        tables_json TEXT NOT NULL,
        mean_confidence REAL NOT NULL,
        source_path TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS ocr_fields (
        id INTEGER PRIMARY KEY,
        document_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        name TEXT NOT NULL,
        value_text TEXT NOT NULL,
        value_num REAL,
        page_no INTEGER NOT NULL,
        bbox_json TEXT NOT NULL,
        confidence REAL NOT NULL,
        rule TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS ix_ocr_pages_doc ON ocr_pages (project_id, document_id, page_no)",
    "CREATE INDEX IF NOT EXISTS ix_ocr_fields_doc ON ocr_fields (project_id, document_id, name)",
)


def _apply_ocr_schema(conn: sqlite3.Connection, ctx: MigrationContext) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in _OCR_SCHEMA_STATEMENTS:
            conn.execute(statement)
        _record(conn, _MIGRATION_3, ctx)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# Migration 4 — audio transcripts and minute items (5.4)
# ---------------------------------------------------------------------------

# No value/amount column anywhere below, and that is deliberate: a figure
# heard in a recording is never a fact (spec 5.4 D3). Audio stores what was
# SAID, with the second at which it was said, and nothing numeric.

_AUDIO_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS audio_media (
        id INTEGER PRIMARY KEY,
        document_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        source_path TEXT NOT NULL,
        language TEXT NOT NULL,
        language_probability REAL NOT NULL,
        duration_s REAL NOT NULL,
        model_name TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS audio_segments (
        id INTEGER PRIMARY KEY,
        document_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        start_s REAL NOT NULL,
        end_s REAL NOT NULL,
        text TEXT NOT NULL,
        avg_logprob REAL NOT NULL,
        no_speech_prob REAL NOT NULL,
        confidence REAL NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS audio_items (
        id INTEGER PRIMARY KEY,
        document_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        quote TEXT NOT NULL,
        start_s REAL NOT NULL,
        end_s REAL NOT NULL,
        seq INTEGER NOT NULL,
        owner TEXT NOT NULL,
        rule TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS ix_audio_media_doc ON audio_media (project_id, document_id)",
    "CREATE INDEX IF NOT EXISTS ix_audio_segments_doc ON audio_segments (project_id, document_id, seq)",
    "CREATE INDEX IF NOT EXISTS ix_audio_items_doc ON audio_items (project_id, document_id, kind)",
)


def _apply_audio_schema(conn: sqlite3.Connection, ctx: MigrationContext) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in _AUDIO_SCHEMA_STATEMENTS:
            conn.execute(statement)
        _record(conn, _MIGRATION_4, ctx)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# Migration 5 — learned observations and preferences (5.5)
# ---------------------------------------------------------------------------

# Nothing below is a trust badge and no value here is ever promoted to a fact
# (spec 5.5 D4). ``value`` holds what the user herself confirmed, ``source_kind``
# says which of the three ways she confirmed it, and neither ever crosses into
# the FactStore. ``norm_version`` travels with every key because changing the
# normaliser without a recompute repartitions history (D3).

_LEARN_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS learned_observations (
        id INTEGER PRIMARY KEY,
        project_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        key_raw TEXT NOT NULL,
        key_norm TEXT NOT NULL,
        norm_version INTEGER NOT NULL,
        value TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        observed_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS learned_preferences (
        id INTEGER PRIMARY KEY,
        project_id TEXT NOT NULL,
        text_de TEXT NOT NULL,
        applies_when TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        priority INTEGER NOT NULL,
        active INTEGER NOT NULL,
        created_at TEXT NOT NULL,
        deactivated_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS ix_learned_obs_key"
    " ON learned_observations (project_id, scope, key_norm)",
    # Idempotency for the history importer (D11). Live observations carry
    # batch_id = '' and are deliberately outside this constraint: the same
    # vendor booked to the same Konto forty times is forty observations, and
    # collapsing them would destroy the count the whole phase exists to produce.
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_learned_obs_batch"
    " ON learned_observations (project_id, batch_id, source_ref)"
    " WHERE batch_id <> ''",
    "CREATE INDEX IF NOT EXISTS ix_learned_prefs_project"
    " ON learned_preferences (project_id, active, priority DESC)",
)


def _apply_learn_schema(conn: sqlite3.Connection, ctx: MigrationContext) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in _LEARN_SCHEMA_STATEMENTS:
            conn.execute(statement)
        _record(conn, _MIGRATION_5, ctx)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# Migration 6 — DATEV profile and export log (5.7a)
# ---------------------------------------------------------------------------

# The profile is the user's DATEV setup, not a derived value: a wrong Beraternummer
# is a rejected import, so every field here is entered once and refused when
# absent (spec 5.7a D1). ``datev_exports`` is append-only — it is where 5.10's
# GoBD trail for an outgoing Buchungsstapel starts rather than being retrofitted
# later, because "which file did that Konto leave in" is a question she may be
# asked years after the export.

_DATEV_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS datev_profile (
        project_id TEXT PRIMARY KEY,
        beraternummer TEXT NOT NULL,
        mandantennummer TEXT NOT NULL,
        wirtschaftsjahr_beginn TEXT NOT NULL,
        sachkontenlaenge INTEGER NOT NULL,
        kontenrahmen TEXT NOT NULL,
        waehrung TEXT NOT NULL,
        updated_at TEXT NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS datev_exports (
        id INTEGER PRIMARY KEY,
        project_id TEXT NOT NULL,
        file_name TEXT NOT NULL,
        belegart TEXT NOT NULL,
        datum_von TEXT NOT NULL,
        datum_bis TEXT NOT NULL,
        zeilen INTEGER NOT NULL,
        ausgeschlossen INTEGER NOT NULL,
        created_at TEXT NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS ix_datev_exports_project"
    " ON datev_exports (project_id, created_at DESC)",
)


def _apply_datev_schema(conn: sqlite3.Connection, ctx: MigrationContext) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in _DATEV_SCHEMA_STATEMENTS:
            conn.execute(statement)
        _record(conn, _MIGRATION_6, ctx)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


_MIGRATION_1 = Migration(1, "central-schema", _apply_central_schema)
_MIGRATION_2 = Migration(2, "fold-engine-store", _apply_engine_fold_in)
_MIGRATION_3 = Migration(3, "ocr-pages-and-fields", _apply_ocr_schema)
_MIGRATION_4 = Migration(4, "audio-transcripts-and-minutes", _apply_audio_schema)
_MIGRATION_5 = Migration(5, "learned-observations-and-preferences", _apply_learn_schema)
_MIGRATION_6 = Migration(6, "datev-profile-and-exports", _apply_datev_schema)

MIGRATIONS: tuple[Migration, ...] = (
    _MIGRATION_1, _MIGRATION_2, _MIGRATION_3, _MIGRATION_4, _MIGRATION_5,
    _MIGRATION_6,
)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def run_migrations(
    db_path: Path | str,
    *,
    app_build: str | None = None,
    legacy_engine_db: Path | str | None = None,
) -> MigrationReport:
    """Bring ``db_path`` to this build's schema version; refuse on any doubt."""
    if sqlite3.sqlite_version_info < _MIN_SQLITE_VERSION:
        raise MigrationError(
            "SQLite ist zu alt fuer STRICT-Tabellen "
            f"(gefunden {sqlite3.sqlite_version}, benoetigt >= 3.37)."
        )
    if app_build is None:
        from app.core.config import settings  # lazy: keep module importable standalone

        app_build = settings.app_build

    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    ctx = MigrationContext(
        db_path=db_path,
        app_build=app_build,
        legacy_engine_db=Path(legacy_engine_db) if legacy_engine_db else None,
        now_iso=_utc_now_iso,
    )
    report = MigrationReport()

    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                checksum TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                app_build TEXT NOT NULL
            ) STRICT
            """
        )

        recorded = {
            row[0]: (row[1], row[2])
            for row in conn.execute(
                "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
        }
        known_max = MIGRATIONS[-1].version
        future = sorted(version for version in recorded if version > known_max)
        if future:
            raise MigrationVersionError(
                f"Datenbank {db_path.name} kennt Schema-Version {future[-1]}, dieser "
                f"Build nur {known_max} - Downgrade wird verweigert."
            )
        expected_prefix = list(range(1, len(recorded) + 1))
        if sorted(recorded) != expected_prefix:
            raise MigrationIntegrityError(
                f"Migrationshistorie in {db_path.name} ist lueckenhaft "
                f"({sorted(recorded)}) - manuell pruefen."
            )
        for migration in MIGRATIONS:
            if migration.version not in recorded:
                continue
            _name, checksum = recorded[migration.version]
            expected = migration_checksum(migration)
            if checksum != expected:
                raise MigrationIntegrityError(
                    f"Checksumme von Migration {migration.version} "
                    f"({migration.name}) weicht ab - eine bereits angewandte "
                    "Migration wurde nachtraeglich veraendert. Abbruch."
                )

        for migration in MIGRATIONS:
            if migration.version in recorded:
                continue
            extra = migration.apply(conn, ctx) or {}
            row = conn.execute(
                "SELECT checksum FROM schema_migrations WHERE version = ?",
                (migration.version,),
            ).fetchone()
            if row is None or row[0] != migration_checksum(migration):
                raise MigrationIntegrityError(
                    f"Migration {migration.version} ({migration.name}) hat sich "
                    "nicht korrekt verbucht. Abbruch."
                )
            report.applied.append(f"{migration.version} {migration.name}")
            report.folded_tables.update(extra.get("folded_tables") or {})
            report.notes.extend(extra.get("notes") or [])

        report.schema_version = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()[0]
    finally:
        conn.close()

    # Post-check: a folded store must stay folded. If migration 2 is recorded
    # but the legacy file (re)appears, someone restored an old store or a
    # rename failed post-commit - both need a human, not a guess.
    if (
        ctx.legacy_engine_db is not None
        and ctx.legacy_engine_db.exists()
        and report.schema_version >= _MIGRATION_2.version
        and not report.applied
    ):
        raise MigrationError(
            f"Legacy-Engine-Store {ctx.legacy_engine_db} existiert, obwohl der "
            "Fold-in bereits verbucht ist - Datei umbenennen/entfernen oder "
            "Konfiguration pruefen."
        )
    return report


def record_audit_event(
    db: Path | str | sqlite3.Connection,
    *,
    actor: str,
    action: str,
    object_type: str,
    object_id: str | None = None,
    client_id: str | None = None,
    result: str = "OK",
    detail: str | None = None,
) -> int:
    """Append one audit event; returns its event_id."""
    own_connection = not isinstance(db, sqlite3.Connection)
    conn = connect(db) if own_connection else db
    try:
        cursor = conn.execute(
            "INSERT INTO audit_events (ts, actor, action, object_type, object_id, "
            "client_id, result, detail_redacted) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _utc_now_iso(),
                actor,
                action,
                object_type,
                object_id,
                client_id,
                result,
                detail,
            ),
        )
        if own_connection:
            conn.commit()
        return int(cursor.lastrowid)
    finally:
        if own_connection:
            conn.close()
