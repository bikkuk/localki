"""Task 2.2 acceptance: stage-then-swap re-ingestion (PROJECT.md 5, Phase 2).

Re-ingestion must never destroy the previous version before the new one is
complete. The new version is staged into a separate staging database
(``<engine_db>.staging.v<version_id>.db``, tracked in the ``ingest_versions``
registry) and activated old->new in a single SQLite transaction on the live
database. Consequences under test:

* a completed re-ingest atomically replaces the old version (no mixed state),
* a failed re-ingest leaves the previous version untouched and answering,
* a process KILL between parse and activation (fault injection via
  ``LOCALKI_INGEST_FAULT=before_activate`` in a real subprocess) leaves the
  previous version answering queries,
* the cleanup task removes orphaned staging databases and registry rows.

Runs fully offline: Ollama and Chroma are patched out; the SQL LLM returns a
shape-rejected statement so the deterministic aggregation rebuild (6.14)
must produce the exact sum over the live ingested table.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from unittest.mock import patch

from openpyxl import Workbook

from engines.spreadsheet import engine_config
from engines.spreadsheet import query as text_to_sql
from engines.spreadsheet import snapshot

ROW_COUNT = 40
V1_SUM = float(ROW_COUNT * (ROW_COUNT + 1) // 2)          # Betrag = 1..40
V2_SUM = V1_SUM * 1000.0                                   # Betrag = 1000..40000
QUESTION = "Was ist die Summe der Betrag im Blatt Daten?"
SHEET = "Daten"

BACKEND_ROOT = Path(__file__).resolve().parents[3]

DRIVER_SOURCE = dedent(
    """
    import sys

    backend_root = sys.argv[1]
    sys.path.insert(0, backend_root)

    from unittest.mock import patch

    from engines.spreadsheet import engine_config, snapshot

    engine_config.configure(
        engine_db_path=sys.argv[2],
        engine_chroma_dir=sys.argv[3],
        engine_log_dir=sys.argv[4],
    )
    with (
        patch.object(snapshot, "ollama_available", return_value=False),
        patch.object(snapshot, "get_chroma_client", side_effect=RuntimeError("offline test")),
    ):
        snapshot.discover_schema(sys.argv[5])
    print("FEHLER: Fault-Injection hat nicht gefeuert", file=sys.stderr)
    sys.exit(3)
    """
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


class StageThenSwapTest(unittest.TestCase):
    """Acceptance test for trust repair 2.2."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.db_path = self.tmp_path / "schema_store.db"
        engine_config.reset_configuration()
        self.addCleanup(engine_config.reset_configuration)
        engine_config.configure(
            engine_db_path=str(self.db_path),
            engine_chroma_dir=str(self.tmp_path / "chroma"),
            engine_log_dir=str(self.tmp_path / "logs"),
        )
        self.xlsx_path = self.tmp_path / "swap_test.xlsx"
        self.table_name = snapshot.sanitize_table_name(
            self.xlsx_path.name, SHEET, str(self.xlsx_path.resolve())
        )

    # -- helpers ------------------------------------------------------------

    def _ingest(self) -> dict:
        with (
            patch.object(snapshot, "ollama_available", return_value=False),
            patch.object(snapshot, "get_chroma_client", side_effect=RuntimeError("offline test")),
        ):
            return snapshot.discover_schema(str(self.xlsx_path))

    def _query_sum(self) -> float:
        with (
            patch.object(text_to_sql, "get_sql_llm", return_value=_RejectedSqlLlm(self.table_name)),
            patch.object(text_to_sql, "get_embedding_model", side_effect=RuntimeError("offline test")),
        ):
            result = text_to_sql.query_excel_data(QUESTION, self.xlsx_path.name)
        self.assertTrue(result["success"], result.get("error"))
        self.assertEqual(result["selected_sheet"], SHEET)
        return result["result_rows"][0]["total_value"]

    def _registry_rows(self) -> list[tuple]:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                "SELECT version_id, status, staging_db_path FROM ingest_versions ORDER BY version_id"
            ).fetchall()
        finally:
            conn.close()

    def _staging_files(self) -> list[Path]:
        return sorted(self.tmp_path.glob(f"{self.db_path.name}.staging.v*"))

    # -- acceptance: completed re-ingest swaps atomically ---------------------

    def test_reingest_swaps_atomically_and_cleans_up(self) -> None:
        _write_workbook(self.xlsx_path, factor=1)
        summary_v1 = self._ingest()
        self.assertEqual(summary_v1["total_rows"], ROW_COUNT)
        self.assertEqual(self._query_sum(), V1_SUM)

        _write_workbook(self.xlsx_path, factor=1000)
        summary_v2 = self._ingest()
        self.assertEqual(summary_v2["total_rows"], ROW_COUNT)
        self.assertGreater(
            summary_v2.get("ingest_version", 0), summary_v1.get("ingest_version", 0)
        )

        self.assertEqual(self._query_sum(), V2_SUM)

        statuses = {row[1] for row in self._registry_rows()}
        self.assertIn("ACTIVE", statuses)
        active_rows = [row for row in self._registry_rows() if row[1] == "ACTIVE"]
        self.assertEqual(len(active_rows), 1, "genau eine ACTIVE Version erwartet")
        self.assertEqual(active_rows[0][0], summary_v2["ingest_version"])
        retired_rows = [row for row in self._registry_rows() if row[1] == "RETIRED"]
        self.assertEqual([row[0] for row in retired_rows], [summary_v1["ingest_version"]])

        self.assertEqual(self._staging_files(), [], "keine Staging-Dateien nach Erfolg")

    # -- acceptance: failed re-ingest leaves previous version ----------------

    def test_failed_reingest_preserves_previous_version(self) -> None:
        _write_workbook(self.xlsx_path, factor=1)
        self._ingest()
        self.assertEqual(self._query_sum(), V1_SUM)

        self.xlsx_path.write_bytes(b"kaputt - keine gueltige xlsx-Datei")
        with self.assertRaises(Exception):
            self._ingest()

        self.assertEqual(self._query_sum(), V1_SUM)
        health = {
            item["sheet_name"]: item
            for item in snapshot.build_health_report(None, self.xlsx_path.name)
        }
        self.assertEqual(health[SHEET]["ingest_status"], "COMPLETE")

        failed_rows = [row for row in self._registry_rows() if row[1] == "FAILED"]
        self.assertEqual(len(failed_rows), 1, self._registry_rows())
        self.assertEqual(self._staging_files(), [], "Staging-Datei nach Fehler entfernt")

    # -- acceptance: kill between parse and activate --------------------------

    def test_kill_between_parse_and_activate_preserves_previous_version(self) -> None:
        _write_workbook(self.xlsx_path, factor=1)
        self._ingest()
        self.assertEqual(self._query_sum(), V1_SUM)

        _write_workbook(self.xlsx_path, factor=1000)
        driver = self.tmp_path / "ingest_driver.py"
        driver.write_text(DRIVER_SOURCE, encoding="utf-8")

        env = dict(os.environ)
        env["LOCALKI_INGEST_FAULT"] = "before_activate"
        env["PYTHONPATH"] = str(BACKEND_ROOT)
        proc = subprocess.run(
            [
                sys.executable,
                str(driver),
                str(BACKEND_ROOT),
                str(self.db_path),
                str(self.tmp_path / "chroma"),
                str(self.tmp_path / "logs"),
                str(self.xlsx_path),
            ],
            env=env,
            cwd=str(BACKEND_ROOT),
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(
            proc.returncode,
            snapshot.FAULT_EXIT_CODE,
            f"Fault-Exit erwartet, stdout={proc.stdout!r} stderr={proc.stderr!r}",
        )

        # Previous version still answers after the kill.
        self.assertEqual(self._query_sum(), V1_SUM)

        # Orphaned staging leftovers exist ...
        staging_rows = [row for row in self._registry_rows() if row[1] == "STAGING"]
        self.assertEqual(len(staging_rows), 1, self._registry_rows())
        self.assertTrue(self._staging_files(), "Staging-DB-Datei muss verwaist vorliegen")

        # ... and the cleanup task removes them.
        report = snapshot.cleanup_staged_ingests(str(self.db_path), max_age_seconds=0)
        self.assertGreaterEqual(report.get("abandoned", 0), 1)
        self.assertEqual(self._staging_files(), [], "keine Staging-Dateien nach Cleanup")
        self.assertEqual(
            [row for row in self._registry_rows() if row[1] == "STAGING"],
            [],
            "keine verwaisten STAGING-Zeilen nach Cleanup",
        )

        # Old version still answers after cleanup.
        self.assertEqual(self._query_sum(), V1_SUM)

    # -- cleanup task is safe when there is nothing to do ---------------------

    def test_cleanup_is_noop_when_nothing_staged(self) -> None:
        _write_workbook(self.xlsx_path, factor=1)
        self._ingest()
        report = snapshot.cleanup_staged_ingests(str(self.db_path), max_age_seconds=0)
        self.assertEqual(report.get("abandoned", 0), 0)
        self.assertEqual(self._staging_files(), [])


if __name__ == "__main__":
    unittest.main()
