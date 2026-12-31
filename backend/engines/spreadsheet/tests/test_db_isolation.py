"""Task 2.6 acceptance: test-DB isolation (PROJECT.md 5, Phase 2).

Pre-2.6 defects:
  - The API regression suite ingested its fixture through whatever backend was
    running on 127.0.0.1:8000 — i.e. into the PRODUCTION engine store
    (schema_store.db, workbooks/, chroma). formel_demo.xlsx and sample.xlsx
    were left behind in the production store as live evidence.
  - Twelve backend modules hardcoded the home-directory storage root
    (learning.db, sessions.db, structure_registry.db, corrections, audit log,
    watcher, error log), so even a backend booted with redirected RAG_ env
    storage still wrote into the real home directory at startup.

2.6 contract:
  - ``settings.app_home`` (env ``RAG_APP_HOME``) is the single storage root:
    ``data_dir`` and ``chroma_dir`` derive from it unless explicitly set, and
    every backend module resolves its storage path from settings at call time.
    Defaults are byte-identical to the old layout.
  - A real backend booted via ``tests.backend_harness.isolated_backend`` with
    a throwaway RAG_APP_HOME ingests entirely into that throwaway store; the
    production store (whatever the current environment says it is) is not
    created, opened, or modified.
  - Repo grep criterion: no backend module outside the two documented config
    seams (``app/core/config.py``, ``engines/spreadsheet/engine_config.py``)
    contains a home-directory storage literal.

The boot test runs fully offline: Ollama is pointed at an unroutable loopback
port (probes fail fast and are tolerated) and the engine chroma embedding mode
is ``hash`` (no BGE model load).
"""

from __future__ import annotations

import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[3]


def _write_sample_workbook() -> Path:
    """Build a small three-sheet workbook, so the repo ships no data files."""
    import tempfile

    from openpyxl import Workbook

    workbook = Workbook()
    sales = workbook.active
    sales.title = "Sales"
    sales.append(["OrderID", "Date", "Region", "Product", "Revenue", "Cost"])
    for i in range(1, 21):
        sales.append([i, f"2024-01-{i:02d}", ["North", "South"][i % 2], "Alpha", 1000 + i, 600 + i])
    budget = workbook.create_sheet("Budget")
    budget.append(["Region", "Quarter", "Budget"])
    for i in range(1, 6):
        budget.append(["North", f"Q{i % 4 + 1}", 5000 + i])
    adjustments = workbook.create_sheet("Adjustments")
    adjustments.append(["OrderID", "Reason", "Amount"])
    for i in range(1, 6):
        adjustments.append([i, "Rabatt", -10 * i])
    path = Path(tempfile.mkdtemp(prefix="localki-test-")) / "sample.xlsx"
    workbook.save(path)
    return path


FIXTURE_WORKBOOK = _write_sample_workbook()

# Built by concatenation so this file never matches its own needles.
HOME_LITERAL_NEEDLE = ".rag-" + "workstation"
PATH_HOME_NEEDLE = "Path.home" + "()"


def _fresh_settings(env: dict[str, str]):
    """Return a Settings instance built from exactly the given env overrides."""
    from app.core.config import Settings

    with patch.dict(os.environ, env, clear=False):
        return Settings(_env_file=None)


def _production_snapshot() -> dict[str, tuple[int, int]]:
    """Map every file in the CONFIGURED production store to (size, mtime_ns).

    "Production" is whatever the current environment resolves to — the same
    resolution the real backend would use (including backend/.env).
    """
    from app.core.config import Settings

    settings = Settings(_env_file=str(BACKEND_ROOT / ".env"))
    roots = {Path(settings.app_home)}
    engine_db = Path(settings.engine_db_path)
    if not str(engine_db).startswith(str(settings.app_home)):
        roots.add(engine_db.parent)
    snapshot: dict[str, tuple[int, int]] = {}
    for root in roots:
        if not root.exists():
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for filename in filenames:
                file_path = Path(dirpath) / filename
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                snapshot[str(file_path)] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


class NoHardcodedStoragePathTest(unittest.TestCase):
    """Repo grep criterion: home-directory storage literals only in config seams."""

    ALLOWED = {
        BACKEND_ROOT / "app" / "core" / "config.py",
        BACKEND_ROOT / "engines" / "spreadsheet" / "engine_config.py",
    }

    def _offenders(self, needle: str) -> list[str]:
        offenders: list[str] = []
        for py_file in BACKEND_ROOT.rglob("*.py"):
            parts = set(py_file.parts)
            if ".venv" in parts or "__pycache__" in parts or "site-packages" in parts:
                continue
            if py_file in self.ALLOWED:
                continue
            try:
                text = py_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if needle in text:
                offenders.append(str(py_file.relative_to(BACKEND_ROOT)))
        return sorted(offenders)

    def test_no_rag_workstation_literal_outside_config_seams(self):
        offenders = self._offenders(HOME_LITERAL_NEEDLE)
        self.assertEqual(
            offenders, [],
            "hardcoded app-home literal outside the config seams: " + ", ".join(offenders),
        )

    def test_no_path_home_outside_config_seams(self):
        offenders = self._offenders(PATH_HOME_NEEDLE)
        self.assertEqual(
            offenders, [],
            PATH_HOME_NEEDLE + " storage default outside the config seams: " + ", ".join(offenders),
        )


class AppHomeSettingsTest(unittest.TestCase):
    """RAG_APP_HOME is the single storage root; explicit overrides still win."""

    def test_app_home_env_rebases_all_storage(self):
        with TemporaryDirectory() as tmp:
            settings = _fresh_settings({"RAG_APP_HOME": tmp})
            app_home = Path(tmp)
            self.assertEqual(Path(settings.app_home), app_home)
            self.assertEqual(Path(settings.data_dir), app_home / "data")
            self.assertEqual(Path(settings.chroma_dir), app_home / "chroma")
            # 3.1: the engine store lives inside the central localki.sqlite3.
            self.assertEqual(
                Path(settings.central_db_path),
                app_home / "data" / "localki.sqlite3",
            )
            self.assertEqual(
                Path(settings.engine_db_path),
                app_home / "data" / "localki.sqlite3",
            )
            self.assertEqual(
                Path(settings.engine_chroma_dir),
                app_home / "data" / "spreadsheet" / "chroma",
            )

    def test_explicit_data_dir_override_beats_app_home(self):
        with TemporaryDirectory() as tmp:
            explicit = str(Path(tmp) / "elsewhere")
            settings = _fresh_settings({"RAG_APP_HOME": tmp, "RAG_DATA_DIR": explicit})
            self.assertEqual(Path(settings.data_dir), Path(explicit))
            self.assertEqual(
                Path(settings.engine_db_path),
                Path(explicit) / "localki.sqlite3",
            )

    def test_default_app_home_matches_legacy_layout(self):
        settings = _fresh_settings({})
        # expanduser instead of the Path-home spelling so the grep test above
        # never matches this file's own source.
        expected_home = Path(os.path.expanduser("~")) / (".rag-" + "workstation")
        if "RAG_APP_HOME" in os.environ:  # ambient override wins by design
            expected_home = Path(os.environ["RAG_APP_HOME"])
        self.assertEqual(Path(settings.app_home), expected_home)
        self.assertEqual(Path(settings.data_dir), expected_home / "data")
        self.assertEqual(Path(settings.chroma_dir), expected_home / "chroma")


class WarningLogFollowsConfigTest(unittest.TestCase):
    """The rotating WARNING log lands in the CONFIGURED engine log dir.

    Pre-2.6 defect (found by scripts/run_fast_suite.py on its first run): the
    handler was attached at import time with the then-configured path baked
    in, so every later warning — including those from tests running with a
    temp engine_log_dir — was appended to the PRODUCTION localki.log.
    """

    def test_warning_lands_in_configured_log_dir(self):
        import logging

        from engines.spreadsheet import engine_config
        from engines.spreadsheet.runtime_observability import _ConfigAwareRotatingHandler

        engine_config.reset_configuration()
        self.addCleanup(engine_config.reset_configuration)
        with TemporaryDirectory() as tmp:
            engine_config.configure(engine_log_dir=str(Path(tmp) / "logs"))
            try:
                probe_message = "2.6-Isolationsprobe: Warnung muss in das konfigurierte Log."
                logging.getLogger("schema_discovery").warning(probe_message)
                for handler in logging.getLogger().handlers:
                    handler.flush()
                log_file = Path(tmp) / "logs" / "localki.log"
                self.assertTrue(
                    log_file.exists(),
                    "warning log not created in the configured engine_log_dir",
                )
                self.assertIn(
                    probe_message,
                    log_file.read_text(encoding="utf-8", errors="replace"),
                )
            finally:
                # Release the handler's open file so the temp dir can be
                # removed (Windows lock); the next warning reopens it at the
                # then-configured path.
                for handler in logging.getLogger().handlers:
                    if isinstance(handler, _ConfigAwareRotatingHandler):
                        handler.close()


class IsolatedBackendBootTest(unittest.TestCase):
    """A real backend boots against a throwaway store; production stays untouched."""

    def test_ingest_lands_in_throwaway_store_only(self):
        # Lazy import: in the RED state the harness does not exist yet and the
        # other tests in this module must still run.
        from engines.spreadsheet.tests.backend_harness import isolated_backend

        import requests

        self.assertTrue(FIXTURE_WORKBOOK.exists(), f"missing fixture {FIXTURE_WORKBOOK}")
        production_before = _production_snapshot()

        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with isolated_backend(
                tmp,
                ollama_base_url="http://127.0.0.1:9",  # unroutable: offline boot
                extra_env={"RAG_ENGINE_CHROMA_EMBEDDING_MODE": "hash"},
            ) as backend:
                root = requests.get(backend.base_url + "/", timeout=10)
                self.assertEqual(root.status_code, 200)

                with FIXTURE_WORKBOOK.open("rb") as fh:
                    response = requests.post(
                        backend.base_url + "/api/spreadsheet/projects/isolation-test/workbooks",
                        files={"file": (FIXTURE_WORKBOOK.name, fh)},
                        timeout=600,
                    )
                self.assertEqual(response.status_code, 200, response.text[:2000])
                payload = response.json()
                self.assertGreaterEqual(int(payload.get("sheets_processed") or 0), 3, payload)

                app_home = Path(backend.app_home)
                # Per-Mandant isolation: engine tables live under a
                # project-scoped DB, not the shared central localki.sqlite3
                # (single-Mandant DB pinning, see routes/spreadsheet.py).
                project_root = app_home / "data" / "spreadsheet" / "projects" / "isolation-test"
                engine_db = project_root / "localki.sqlite3"
                uploaded = project_root / "workbooks" / FIXTURE_WORKBOOK.name
                self.assertTrue(engine_db.exists(), "project-scoped DB missing from throwaway store")
                self.assertTrue(uploaded.exists(), "uploaded workbook missing from throwaway store")

                conn = sqlite3.connect(str(engine_db))
                try:
                    workbook_rows = conn.execute(
                        "SELECT COUNT(*) FROM workbook_files"
                    ).fetchone()[0]
                    active_versions = conn.execute(
                        "SELECT COUNT(*) FROM ingest_versions WHERE status = 'ACTIVE'"
                    ).fetchone()[0]
                finally:
                    conn.close()
                self.assertGreaterEqual(workbook_rows, 1)
                self.assertGreaterEqual(active_versions, 1)

                # The central store (app-wide bookkeeping, untouched by
                # per-Mandant engine DB pinning) still went through the 3.1
                # migration runner during this backend's own lifespan.
                central_db = app_home / "data" / "localki.sqlite3"
                central_conn = sqlite3.connect(str(central_db))
                try:
                    migration_rows = central_conn.execute(
                        "SELECT COUNT(*) FROM schema_migrations"
                    ).fetchone()[0]
                finally:
                    central_conn.close()
                self.assertGreaterEqual(migration_rows, 2)

                # App-2 lifespan stores must land in the throwaway home too.
                for store_name in ("learning.db", "sessions.db", "structure_registry.db"):
                    self.assertTrue(
                        (app_home / store_name).exists(),
                        f"{store_name} not redirected into the throwaway app home",
                    )

        self.assertEqual(
            _production_snapshot(),
            production_before,
            "production store changed during an isolated-backend run",
        )

    def test_two_mandanten_never_cross_answer(self):
        """Per-Mandant DB pinning: ingesting the same filename for one
        project must not make it answerable under a different project_id —
        the concrete failure mode this guards against is one Mandant's
        numbers silently answering another Mandant's question."""
        from engines.spreadsheet.tests.backend_harness import isolated_backend

        import requests

        self.assertTrue(FIXTURE_WORKBOOK.exists(), f"missing fixture {FIXTURE_WORKBOOK}")

        with TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            with isolated_backend(
                tmp,
                ollama_base_url="http://127.0.0.1:9",  # unroutable: offline boot
                extra_env={"RAG_ENGINE_CHROMA_EMBEDDING_MODE": "hash"},
            ) as backend:
                with FIXTURE_WORKBOOK.open("rb") as fh:
                    response = requests.post(
                        backend.base_url + "/api/spreadsheet/projects/mandant-a/workbooks",
                        files={"file": (FIXTURE_WORKBOOK.name, fh)},
                        timeout=600,
                    )
                self.assertEqual(response.status_code, 200, response.text[:2000])

                # mandant-b has never ingested anything: same workbook_id must
                # be unresolvable under its (separate, empty) project store.
                health = requests.get(
                    backend.base_url
                    + f"/api/spreadsheet/projects/mandant-b/workbooks/{FIXTURE_WORKBOOK.name}/health",
                    timeout=30,
                )
                self.assertEqual(health.status_code, 404, health.text[:2000])

                # mandant-a can still see its own workbook.
                health_a = requests.get(
                    backend.base_url
                    + f"/api/spreadsheet/projects/mandant-a/workbooks/{FIXTURE_WORKBOOK.name}/health",
                    timeout=30,
                )
                self.assertEqual(health_a.status_code, 200, health_a.text[:2000])

                app_home = Path(backend.app_home)
                projects_root = app_home / "data" / "spreadsheet" / "projects"
                db_a = projects_root / "mandant-a" / "localki.sqlite3"
                db_b = projects_root / "mandant-b" / "localki.sqlite3"
                self.assertTrue(db_a.exists())
                conn_a = sqlite3.connect(str(db_a))
                try:
                    rows_a = conn_a.execute("SELECT COUNT(*) FROM workbook_files").fetchone()[0]
                finally:
                    conn_a.close()
                self.assertGreaterEqual(rows_a, 1, "mandant-a's own store must hold its ingest")
                if db_b.exists():
                    # The 404 health lookup above opens a connection and
                    # snapshot.py's CREATE TABLE IF NOT EXISTS materialises
                    # the (empty) schema — harmless. What must stay zero is
                    # rows: mandant-a's ingest must never appear here.
                    conn_b = sqlite3.connect(str(db_b))
                    try:
                        tables_b = {
                            row[0]
                            for row in conn_b.execute(
                                "SELECT name FROM sqlite_master WHERE type = 'table'"
                            ).fetchall()
                        }
                        rows_b = (
                            conn_b.execute("SELECT COUNT(*) FROM workbook_files").fetchone()[0]
                            if "workbook_files" in tables_b
                            else 0
                        )
                    finally:
                        conn_b.close()
                    self.assertEqual(rows_b, 0, "mandant-b must not get mandant-a's ingested rows")


if __name__ == "__main__":
    unittest.main()
