"""Phase 5.2: one classify-and-delegate rule, four callers (spec §1c, §5).

The invariant under test is Task 1.5's, restated: a workbook is NEVER a
document. Before 5.2 this held only because one route body said so; the
folder watcher, which said nothing, silently discarded every .xlsx that
landed in a watched folder.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.intake import IntakeOutcome, classify, ingest_path


class ClassifyTest(unittest.TestCase):
    def test_workbooks_are_spreadsheets(self):
        for name in ("Umsatz.xlsx", "UMSATZ.XLSX", "alt.xls", "a/b/Bilanz 2024.xlsx"):
            self.assertEqual(classify(name), "spreadsheet", name)

    def test_a_workbook_is_never_a_document(self):
        # PROJECT.md Task 1.5. If this ever fails, numbers can be hallucinated.
        for name in ("Umsatz.xlsx", "alt.xls"):
            self.assertNotEqual(classify(name), "document", name)

    def test_every_supported_document_suffix_classifies_as_document(self):
        from core.ai_core.memory.document_loader import SUPPORTED_SUFFIXES

        for suffix in SUPPORTED_SUFFIXES:
            self.assertEqual(classify(f"Beleg{suffix}"), "document", suffix)

    def test_unknown_suffixes_are_unsupported(self):
        for name in ("archiv.zip", "notiz", "skript.exe", "daten.csv"):
            self.assertEqual(classify(name), "unsupported", name)


class _FakeIngestResponse:
    file_name = "Umsatz.xlsx"
    sheets_processed = 3
    total_rows = 412
    total_chunks = 9
    completeness = "OK"
    errors: list[str] = []
    health_report: list = []

    def model_dump(self) -> dict:
        return {"workbook_id": self.file_name, "sheets_processed": self.sheets_processed}


class DelegationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        from app.core import central_db
        from engines.spreadsheet.tests import redirect_archive

        db = self.tmp / "localki.sqlite3"
        central_db.run_migrations(db, app_build="test")
        redirect_archive(self, db, self.tmp)

    def test_a_workbook_goes_to_the_engine_and_never_to_the_knowledge_service(self):
        path = self.tmp / "Umsatz.xlsx"
        path.write_bytes(b"PK\x03\x04 not really a workbook")
        with patch("app.api.routes.spreadsheet.ingest_workbook_for_project",
                   return_value=_FakeIngestResponse()) as engine, \
             patch("app.core.services.get_knowledge_service") as knowledge:
            outcome = ingest_path("muster-gmbh", path)
        engine.assert_called_once()
        knowledge.assert_not_called()
        self.assertEqual(outcome.kind, "spreadsheet")
        self.assertEqual(outcome.status, "OK")
        self.assertIn("3", outcome.text_de)
        self.assertIn("412", outcome.text_de)
        self.assertEqual(outcome.tick, "ok")

    def test_a_document_goes_to_the_knowledge_service_and_never_to_the_engine(self):
        path = self.tmp / "Beleg.pdf"
        path.write_bytes(b"%PDF-1.4")
        service = unittest.mock.MagicMock()
        service.ingest_file.return_value = {"document_id": "abc", "chunk_count": 7}
        with patch("app.core.services.get_knowledge_service", return_value=service), \
             patch("app.api.routes.spreadsheet.ingest_workbook_for_project") as engine:
            outcome = ingest_path("muster-gmbh", path)
        engine.assert_not_called()
        service.ingest_file.assert_called_once()
        self.assertEqual(outcome.kind, "document")
        self.assertEqual(outcome.status, "OK")
        self.assertIn("7", outcome.text_de)

    def test_a_duplicate_document_is_reported_as_skipped_not_as_an_error(self):
        path = self.tmp / "Beleg.pdf"
        path.write_bytes(b"%PDF-1.4")
        service = unittest.mock.MagicMock()
        service.ingest_file.return_value = {"status": "skipped", "document_id": "abc"}
        with patch("app.core.services.get_knowledge_service", return_value=service):
            outcome = ingest_path("muster-gmbh", path)
        self.assertEqual(outcome.status, "SKIPPED")
        self.assertEqual(outcome.tick, "ok")

    def test_document_metadata_reaches_the_knowledge_service(self):
        # Sidebar.tsx collects client_id / fiscal_year / doc_category / notes;
        # the document list renders doc_category and fiscal_year, and
        # doc_category drives its sensitive-category confirmation. Losing
        # these would be a silent regression, not a simplification.
        path = self.tmp / "Beleg.pdf"
        path.write_bytes(b"%PDF-1.4")
        service = unittest.mock.MagicMock()
        service.ingest_file.return_value = {"document_id": "abc", "chunk_count": 2}
        meta = {"client_id": "M-42", "fiscal_year": "2024",
                "doc_category": "Steuerbescheid", "notes": "vorläufig"}
        with patch("app.core.services.get_knowledge_service", return_value=service):
            ingest_path("muster-gmbh", path, metadata=meta)
        self.assertEqual(service.ingest_file.call_args.kwargs["metadata"], meta)

    def test_metadata_is_ignored_for_workbooks_rather_than_crashing(self):
        # The engine takes no metadata dict; passing one must be harmless.
        path = self.tmp / "Umsatz.xlsx"
        path.write_bytes(b"PK")
        with patch("app.api.routes.spreadsheet.ingest_workbook_for_project",
                   return_value=_FakeIngestResponse()):
            outcome = ingest_path("muster-gmbh", path, metadata={"client_id": "M-42"})
        self.assertEqual(outcome.status, "OK")

    def test_an_unsupported_file_refuses_in_german_without_raising(self):
        path = self.tmp / "archiv.zip"
        path.write_bytes(b"PK")
        outcome = ingest_path("muster-gmbh", path)
        self.assertIsInstance(outcome, IntakeOutcome)
        self.assertEqual(outcome.kind, "unsupported")
        self.assertEqual(outcome.status, "REFUSED")
        self.assertEqual(outcome.tick, "warn")
        self.assertIn("archiv.zip", outcome.text_de)

    def test_an_engine_failure_becomes_a_refusal_with_no_path_in_it(self):
        path = self.tmp / "kaputt.xlsx"
        path.write_bytes(b"nope")
        boom = RuntimeError(r"Datenbank nicht gefunden: C:\Users\Beispiel\localki.sqlite3")
        with patch("app.api.routes.spreadsheet.ingest_workbook_for_project", side_effect=boom):
            outcome = ingest_path("muster-gmbh", path)
        self.assertEqual(outcome.status, "REFUSED")
        self.assertNotIn("C:", outcome.text_de)
        self.assertNotIn("\\", outcome.text_de)

    def test_incomplete_sheets_are_warned_about_but_still_count_as_read(self):
        class Sheet:
            sheet_name = "Belege"
            ingest_status = "INCOMPLETE"

        response = _FakeIngestResponse()
        response.health_report = [Sheet()]
        response.completeness = "WITH_ERRORS"
        path = self.tmp / "Umsatz.xlsx"
        path.write_bytes(b"PK")
        with patch("app.api.routes.spreadsheet.ingest_workbook_for_project", return_value=response):
            outcome = ingest_path("muster-gmbh", path)
        self.assertEqual(outcome.status, "WITH_ERRORS")
        self.assertEqual(outcome.tick, "warn")
        self.assertTrue(any("Belege" in w for w in outcome.warnings))


if __name__ == "__main__":
    unittest.main()
