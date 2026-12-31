"""Phase 5.2: the intake routes (spec §6).

The load-bearing assertion is that this route NEVER calls a model. The
announcement is engine output, not generated text — a model asked to
describe a file it cannot verify is exactly the failure class the harness
exists to prevent.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.harness import router
from app.core.intake import IntakeOutcome


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return TestClient(app)


def _parse_sse(body: str) -> list[dict]:
    events = []
    for frame in body.split("\n\n"):
        payload = [line[len("data: "):] for line in frame.splitlines() if line.startswith("data: ")]
        if payload:
            events.append(json.loads("".join(payload)))
    return events


class IntakeRouteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        from app.core.config import settings

        self._old_home = settings.app_home
        settings.app_home = Path(self._tmp.name) / "app-home"
        self.addCleanup(setattr, settings, "app_home", self._old_home)

        # settings.central_db_path is resolved once at construction, so
        # rebasing app_home does NOT move the audit sink. Without this the
        # unpatched intake tests would write audit rows into the production
        # store — which run_fast_suite.py correctly refuses to allow.
        from app.core import central_db

        db_path = Path(self._tmp.name) / "localki.sqlite3"
        central_db.run_migrations(db_path)
        patcher = patch("app.harness.audit._db_path", return_value=db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.client = _client()

    def test_pending_reports_the_folder_and_its_files(self):
        from app.harness.intake_scan import eingang_dir

        (eingang_dir("muster-gmbh") / "Umsatz.xlsx").write_bytes(b"x")
        body = self.client.get("/api/harness/projects/muster-gmbh/intake/pending").json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["files"], ["Umsatz.xlsx"])
        self.assertTrue(body["folder"].endswith("Eingang"))

    def test_an_invalid_mandant_is_refused(self):
        response = self.client.get("/api/harness/projects/..%2F..%2Fetc/intake/pending")
        self.assertIn(response.status_code, (404, 422))

    def test_a_dropped_file_lands_in_eingang_and_is_not_read(self):
        from app.harness.intake_scan import eingang_dir

        with patch("app.api.routes.harness.scan_and_ingest") as scan:
            response = self.client.post(
                "/api/harness/projects/muster-gmbh/files",
                files={"file": ("Umsatz.xlsx", b"data",
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["file_name"], "Umsatz.xlsx")
        scan.assert_not_called()
        self.assertTrue((eingang_dir("muster-gmbh") / "Umsatz.xlsx").exists())

    def test_the_stream_announces_each_file_and_never_calls_a_model(self):
        outcomes = [
            IntakeOutcome(kind="spreadsheet", file_name="Umsatz.xlsx", status="OK",
                          text_de="Umsatz.xlsx eingelesen: 3 Blatt/Blätter, 412 Zeilen.",
                          trace_de="Umsatz.xlsx eingelesen — 3 Blatt/Blätter, vollständig"),
            IntakeOutcome(kind="document", file_name="Beleg.pdf", status="OK",
                          text_de="Beleg.pdf eingelesen: 7 Textabschnitt(e).",
                          trace_de="Beleg.pdf eingelesen — 7 Abschnitt(e)",
                          warnings=["Seite 2 enthielt kaum Text."]),
        ]
        with patch("app.api.routes.harness.scan_and_ingest", return_value=iter(outcomes)), \
             patch("app.harness.loop._chat_via_ollama",
                   side_effect=AssertionError("intake must never call the model")):
            response = self.client.post("/api/harness/projects/muster-gmbh/intake", json={})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = _parse_sse(response.text)
        self.assertEqual([e["event"] for e in events],
                         ["intake", "trace", "intake", "trace", "warning", "done"])
        self.assertEqual(events[0]["file_name"], "Umsatz.xlsx")
        self.assertEqual(events[0]["kind"], "spreadsheet")
        self.assertIn("412", events[0]["text_de"])
        self.assertEqual(events[3]["tool"], "files.ingest")

    def test_an_empty_eingang_yields_only_done(self):
        with patch("app.api.routes.harness.scan_and_ingest", return_value=iter([])):
            response = self.client.post("/api/harness/projects/muster-gmbh/intake", json={})
        self.assertEqual([e["event"] for e in _parse_sse(response.text)], ["done"])

    def test_ready_names_are_passed_through_to_the_scan(self):
        seen = {}

        def fake_scan(project_id, ctx, *, ready=None):
            seen["project_id"] = project_id
            seen["ready"] = ready
            return iter([])

        with patch("app.api.routes.harness.scan_and_ingest", side_effect=fake_scan):
            self.client.post("/api/harness/projects/muster-gmbh/intake",
                             json={"ready": ["Umsatz.xlsx"]})
        self.assertEqual(seen["project_id"], "muster-gmbh")
        self.assertEqual(seen["ready"], {"Umsatz.xlsx"})

    def test_one_audit_row_per_file_naming_the_mandant(self):
        rows = []
        outcome = IntakeOutcome(kind="spreadsheet", file_name="Umsatz.xlsx", status="OK",
                                text_de="ok", trace_de="ok")
        with patch("app.api.routes.harness.scan_and_ingest", return_value=iter([outcome])), \
             patch("app.api.routes.harness.record_tool_call",
                   side_effect=lambda *a, **k: rows.append((a, k))):
            self.client.post("/api/harness/projects/muster-gmbh/intake", json={})
        self.assertEqual(len(rows), 1)
        args = rows[0][0]
        self.assertEqual(args[1], "muster-gmbh")
        self.assertEqual(args[2], "files.ingest")
        self.assertEqual(args[4], "OK")

    def test_a_refused_file_is_audited_as_refused(self):
        rows = []
        outcome = IntakeOutcome(kind="unsupported", file_name="archiv.zip", status="REFUSED",
                                text_de="nicht unterstützt", trace_de="nicht unterstützt",
                                tick="warn", warnings=["Format nicht unterstützt."])
        with patch("app.api.routes.harness.scan_and_ingest", return_value=iter([outcome])), \
             patch("app.api.routes.harness.record_tool_call",
                   side_effect=lambda *a, **k: rows.append(a)):
            response = self.client.post("/api/harness/projects/muster-gmbh/intake", json={})
        self.assertEqual(rows[0][4], "REFUSED")
        events = _parse_sse(response.text)
        self.assertEqual(events[1]["tick"], "warn")


if __name__ == "__main__":
    unittest.main()
