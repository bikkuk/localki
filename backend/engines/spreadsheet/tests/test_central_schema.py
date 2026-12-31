"""Task 3.1 acceptance: central SQLite schema + migration runner (PROJECT.md 5, Phase 3).

One ``localki.sqlite3`` (WAL) holds the central tables — sources, versions,
jobs, audit — created and versioned exclusively by a checksummed migration
runner (V3 10.4): no scattered runtime DDL for central tables, refusal on
checksum tampering and on downgrade, append-only audit. The engine store
folds into the same file via a migration: after fold-in the engine answers
from ``localki.sqlite3`` and the 2.2 stage-then-swap machinery keeps working
against the central file.

Runs fully offline: Ollama and Chroma are patched out; the SQL LLM returns a
shape-rejected statement so the deterministic aggregation rebuild (6.14)
answers from the ingested table.
"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import Workbook

from app.core import central_db
from app.core.config import Settings
from engines.spreadsheet import engine_config
from engines.spreadsheet import query as text_to_sql
from engines.spreadsheet import snapshot

ROW_COUNT = 30
V1_SUM = float(ROW_COUNT * (ROW_COUNT + 1) // 2)          # Betrag = 1..30
V2_SUM = V1_SUM * 1000.0                                   # Betrag = 1000..30000
QUESTION = "Was ist die Summe der Betrag im Blatt Daten?"
SHEET = "Daten"

CENTRAL_TABLES = (
    "schema_migrations",
    "source_documents",
    "source_versions",
    "ingestion_jobs",
    "audit_events",
)


class _RejectedSqlLlm:
    """Returns aliased SQL the strict shape parser rejects (forces rebuild)."""

    def __init__(self, table_name: str) -> None:
        self._sql = f'SELECT SUM(s."Betrag") FROM "{table_name}" s'

    def invoke(self, _prompt: str) -> str:
        return self._sql


def _write_workbook(target: Path, factor: int) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.append(["Posten", "Betrag"])
    for i in range(1, ROW_COUNT + 1):
        ws.append([i, i * factor])
    wb.save(target)
    wb.close()


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {row[0] for row in rows}
    finally:
        conn.close()


def _row_count(db_path: Path, table: str) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    finally:
        conn.close()


class CentralSchemaRunnerTest(unittest.TestCase):
    """The migration runner creates and versions the central schema."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "localki.sqlite3"

    def test_fresh_run_creates_wal_strict_schema_and_records_migrations(self) -> None:
        report = central_db.run_migrations(self.db_path, app_build="test-build")

        self.assertTrue(self.db_path.exists())
        self.assertGreaterEqual(report.schema_version, 2)
        self.assertEqual(len(report.applied), report.schema_version)

        conn = sqlite3.connect(str(self.db_path))
        try:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(journal_mode).lower(), "wal")

            names = {
                row[0]: row[1]
                for row in conn.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            for table in CENTRAL_TABLES:
                self.assertIn(table, names)
                self.assertIn("STRICT", names[table], f"{table} ist nicht STRICT")

            rows = conn.execute(
                "SELECT version, name, checksum, applied_at, app_build "
                "FROM schema_migrations ORDER BY version"
            ).fetchall()
        finally:
            conn.close()

        self.assertEqual([row[0] for row in rows], list(range(1, report.schema_version + 1)))
        for version, _name, checksum, applied_at, app_build in rows:
            migration = central_db.MIGRATIONS[version - 1]
            self.assertEqual(checksum, central_db.migration_checksum(migration))
            self.assertRegex(applied_at, r"^\d{4}-\d{2}-\d{2}T")
            self.assertEqual(app_build, "test-build")

    def test_foreign_keys_enforced_on_runner_connections(self) -> None:
        central_db.run_migrations(self.db_path, app_build="test-build")
        conn = central_db.connect(self.db_path)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO source_versions (source_version_id, source_id, sha256, "
                    "original_filename, media_type, byte_size, vault_relpath, created_at, "
                    "active_state) VALUES ('sv1', 'fehlt', 'abc', 'a.xlsx', "
                    "'application/x', 1, 'vault/a', '2026-07-18T00:00:00', 'STAGED')"
                )
        finally:
            conn.close()

    def test_rerun_is_idempotent_noop(self) -> None:
        central_db.run_migrations(self.db_path, app_build="test-build")
        conn = sqlite3.connect(str(self.db_path))
        try:
            before = conn.execute(
                "SELECT version, checksum, applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()
        finally:
            conn.close()

        report = central_db.run_migrations(self.db_path, app_build="test-build")
        self.assertEqual(report.applied, [])

        conn = sqlite3.connect(str(self.db_path))
        try:
            after = conn.execute(
                "SELECT version, checksum, applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(before, after)

    def test_tampered_applied_migration_refuses(self) -> None:
        central_db.run_migrations(self.db_path, app_build="test-build")
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("UPDATE schema_migrations SET checksum = 'deadbeef' WHERE version = 1")
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(central_db.MigrationIntegrityError) as ctx:
            central_db.run_migrations(self.db_path, app_build="test-build")
        self.assertIn("Checksumme", str(ctx.exception))

    def test_future_schema_version_refuses(self) -> None:
        central_db.run_migrations(self.db_path, app_build="test-build")
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at, app_build) "
                "VALUES (99, 'aus-der-zukunft', 'x', '2099-01-01T00:00:00', 'later')"
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(central_db.MigrationVersionError) as ctx:
            central_db.run_migrations(self.db_path, app_build="test-build")
        self.assertIn("99", str(ctx.exception))

    def test_audit_events_append_only(self) -> None:
        central_db.run_migrations(self.db_path, app_build="test-build")
        central_db.record_audit_event(
            self.db_path,
            actor="test",
            action="UNIT_TEST",
            object_type="test-object",
            object_id="42",
            result="OK",
        )
        self.assertEqual(_row_count(self.db_path, "audit_events"), 1)

        conn = sqlite3.connect(str(self.db_path))
        try:
            with self.assertRaises(sqlite3.IntegrityError) as update_ctx:
                conn.execute("UPDATE audit_events SET action = 'geaendert'")
            self.assertIn("unveraenderlich", str(update_ctx.exception))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM audit_events")
        finally:
            conn.close()
        self.assertEqual(_row_count(self.db_path, "audit_events"), 1)

    def test_llm_sql_blocklist_covers_central_tables(self) -> None:
        for table in CENTRAL_TABLES:
            self.assertIn(table, text_to_sql.DISALLOWED_TABLES, table)


class CentralDefaultsTest(unittest.TestCase):
    """localki.sqlite3 is the default home of both central and engine tables."""

    def test_engine_db_defaults_into_central_file(self) -> None:
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            settings = Settings(app_home=Path(tmp), _env_file=None)
            expected = Path(tmp) / "data" / "localki.sqlite3"
            self.assertEqual(Path(settings.central_db_path), expected)
            self.assertEqual(Path(settings.engine_db_path), expected)

    def test_explicit_engine_db_override_still_wins(self) -> None:
        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            override = Path(tmp) / "anderswo" / "engine.db"
            settings = Settings(app_home=Path(tmp), engine_db_path=override, _env_file=None)
            self.assertEqual(Path(settings.engine_db_path), override)
            self.assertEqual(
                Path(settings.central_db_path), Path(tmp) / "data" / "localki.sqlite3"
            )


class EngineFoldInTest(unittest.TestCase):
    """The legacy engine store folds into localki.sqlite3 and keeps answering."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.legacy_db = self.tmp_path / "data" / "spreadsheet" / "schema_store.db"
        self.central_db_path = self.tmp_path / "data" / "localki.sqlite3"
        self.legacy_db.parent.mkdir(parents=True)
        engine_config.reset_configuration()
        self.addCleanup(engine_config.reset_configuration)
        self.xlsx_path = self.tmp_path / "fold_test.xlsx"
        self.table_name = snapshot.sanitize_table_name(
            self.xlsx_path.name, SHEET, str(self.xlsx_path.resolve())
        )

    def _configure_engine(self, db_path: Path) -> None:
        engine_config.configure(
            engine_db_path=str(db_path),
            engine_chroma_dir=str(self.tmp_path / "chroma"),
            engine_log_dir=str(self.tmp_path / "logs"),
        )

    def _ingest(self) -> dict:
        with (
            patch.object(snapshot, "ollama_available", return_value=False),
            patch.object(snapshot, "get_chroma_client", side_effect=RuntimeError("offline test")),
        ):
            return snapshot.discover_schema(str(self.xlsx_path))

    def _query_sum(self) -> float:
        with (
            patch.object(text_to_sql, "get_sql_llm", return_value=_RejectedSqlLlm(self.table_name)),
            patch.object(
                text_to_sql, "get_embedding_model", side_effect=RuntimeError("offline test")
            ),
        ):
            result = text_to_sql.query_excel_data(QUESTION, self.xlsx_path.name)
        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(result["selected_sheet"], SHEET)
        return result["result_rows"][0]["total_value"]

    def test_fold_in_moves_engine_store_and_engine_keeps_answering(self) -> None:
        self._configure_engine(self.legacy_db)
        _write_workbook(self.xlsx_path, factor=1)
        self._ingest()
        self.assertEqual(self._query_sum(), V1_SUM)
        legacy_tables = _table_names(self.legacy_db)
        legacy_counts = {table: _row_count(self.legacy_db, table) for table in legacy_tables}
        self.assertIn("workbook_files", legacy_tables)

        report = central_db.run_migrations(
            self.central_db_path, app_build="test-build", legacy_engine_db=self.legacy_db
        )

        backup = self.legacy_db.with_name(self.legacy_db.name + ".pre31.bak")
        self.assertFalse(self.legacy_db.exists(), "Legacy-Store muss nach Fold-in weg sein")
        self.assertTrue(backup.exists(), "Legacy-Store muss als .pre31.bak erhalten bleiben")

        central_tables = _table_names(self.central_db_path)
        for table in legacy_tables:
            self.assertIn(table, central_tables, f"{table} fehlt nach Fold-in")
            self.assertEqual(
                _row_count(self.central_db_path, table),
                legacy_counts[table],
                f"Zeilenzahl von {table} weicht nach Fold-in ab",
            )
        self.assertEqual(report.folded_tables, legacy_counts)

        # The engine, pointed at the central file, answers the same sum.
        self._configure_engine(self.central_db_path)
        self.assertEqual(self._query_sum(), V1_SUM)

        # 2.2 stage-then-swap keeps working against the central file.
        _write_workbook(self.xlsx_path, factor=1000)
        summary = self._ingest()
        self.assertGreaterEqual(summary.get("ingest_version", 0), 1)
        self.assertEqual(self._query_sum(), V2_SUM)
        self.assertEqual(
            sorted(self.central_db_path.parent.glob(f"{self.central_db_path.name}.staging.v*")),
            [],
            "keine Staging-Dateien nach erfolgreichem Swap",
        )

        # Central bookkeeping survives the engine swap untouched.
        after_swap = _table_names(self.central_db_path)
        for table in CENTRAL_TABLES:
            self.assertIn(table, after_swap, f"{table} nach Engine-Swap verschwunden")
        self.assertEqual(
            _row_count(self.central_db_path, "schema_migrations"), report.schema_version
        )

    def test_fold_in_without_legacy_store_is_noop(self) -> None:
        report = central_db.run_migrations(
            self.central_db_path,
            app_build="test-build",
            legacy_engine_db=self.tmp_path / "gibt-es-nicht" / "schema_store.db",
        )
        self.assertEqual(report.folded_tables, {})
        self.assertNotIn("workbook_files", _table_names(self.central_db_path))

    def test_rerun_after_fold_in_does_not_refold(self) -> None:
        self._configure_engine(self.legacy_db)
        _write_workbook(self.xlsx_path, factor=1)
        self._ingest()
        central_db.run_migrations(
            self.central_db_path, app_build="test-build", legacy_engine_db=self.legacy_db
        )
        rows_before = _row_count(self.central_db_path, "workbook_files")

        report = central_db.run_migrations(
            self.central_db_path, app_build="test-build", legacy_engine_db=self.legacy_db
        )
        self.assertEqual(report.applied, [])
        self.assertEqual(report.folded_tables, {})
        self.assertEqual(_row_count(self.central_db_path, "workbook_files"), rows_before)


if __name__ == "__main__":
    unittest.main()
