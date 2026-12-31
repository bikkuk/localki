"""Phase 5.2: every intake caller goes through the shared rule (spec §1b, §5).

The regression under test is concrete and was live until this task: the
folder watcher filtered on SUPPORTED_SUFFIXES, which deliberately excludes
.xlsx so workbooks can never be flattened into the document RAG. It then
called svc.ingest_file directly, so a workbook landing in a watched folder
was neither ingested nor refused nor logged. It simply vanished.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from app.core.intake import IntakeOutcome


def _outcome(name: str, kind: str = "spreadsheet") -> IntakeOutcome:
    return IntakeOutcome(kind=kind, file_name=name, status="OK",
                         text_de=f"{name} eingelesen.", trace_de=f"{name} eingelesen",
                         detail={"response": {"workbook_id": name}, "record": {"chunk_count": 3}})


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = Path(self._tmp.name)

    def test_a_workbook_in_a_watched_folder_is_no_longer_discarded(self):
        from core.ai_core.automation.watcher_service import accepts, handle_batch

        workbook = self.folder / "Umsatz.xlsx"
        workbook.write_bytes(b"PK")
        self.assertTrue(accepts(workbook), "the watcher must accept .xlsx again")

        with patch("core.ai_core.automation.watcher_service.ingest_path",
                   return_value=_outcome("Umsatz.xlsx")) as reader:
            summary = handle_batch("muster-gmbh", [workbook])
        reader.assert_called_once()
        self.assertEqual(reader.call_args[0][0], "muster-gmbh")
        self.assertIn("Umsatz.xlsx", summary)

    def test_a_document_in_a_watched_folder_still_works(self):
        from core.ai_core.automation.watcher_service import accepts

        self.assertTrue(accepts(self.folder / "Beleg.pdf"))

    def test_an_unsupported_file_is_still_ignored_by_the_watcher(self):
        from core.ai_core.automation.watcher_service import accepts

        self.assertFalse(accepts(self.folder / "archiv.zip"))

    def test_one_bad_file_does_not_stop_the_rest_of_the_batch(self):
        from core.ai_core.automation.watcher_service import handle_batch

        first, second = self.folder / "a.xlsx", self.folder / "b.xlsx"
        first.write_bytes(b"PK")
        second.write_bytes(b"PK")
        with patch("core.ai_core.automation.watcher_service.ingest_path",
                   side_effect=[RuntimeError("boom"), _outcome("b.xlsx")]) as reader:
            summary = handle_batch("muster-gmbh", [first, second])
        self.assertEqual(reader.call_count, 2)
        self.assertIn("b.xlsx", summary)


class UploadRouteTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def test_the_upload_route_delegates_to_the_shared_rule(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.routes.knowledge import router

        app = FastAPI()
        app.include_router(router, prefix="/api")
        client = TestClient(app)

        with patch("app.api.routes.knowledge.ingest_path",
                   return_value=_outcome("Umsatz.xlsx")) as reader:
            response = client.post(
                "/api/knowledge/projects/muster-gmbh/upload",
                files={"file": ("Umsatz.xlsx", b"PK", "application/octet-stream")},
            )
        self.assertEqual(response.status_code, 200)
        reader.assert_called_once()
        body = response.json()
        self.assertEqual(body["kind"], "spreadsheet")
        self.assertEqual(body["filename"], "Umsatz.xlsx")
        self.assertEqual(body["workbook_id"], "Umsatz.xlsx")

    def test_bulk_folder_ingest_delegates_per_file(self):
        from app.api.routes.knowledge import _ingest_folder_files

        folder = Path(self._tmp.name)
        (folder / "Umsatz.xlsx").write_bytes(b"PK")
        (folder / "Beleg.pdf").write_bytes(b"%PDF")
        (folder / "archiv.zip").write_bytes(b"PK")

        meta = {"client_id": "M-42", "fiscal_year": "2024", "doc_category": "", "notes": ""}
        with patch("app.api.routes.knowledge.ingest_path",
                   side_effect=lambda pid, path, name="", metadata=None: _outcome(path.name)) as reader:
            results = _ingest_folder_files("muster-gmbh", folder, meta)
        read_names = sorted(call[0][1].name for call in reader.call_args_list)
        self.assertEqual(read_names, ["Beleg.pdf", "Umsatz.xlsx"])
        self.assertEqual(len(results), 2)
        self.assertEqual(reader.call_args_list[0].kwargs["metadata"], meta)

    def test_the_upload_route_passes_the_users_labels_through(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.api.routes.knowledge import router

        app = FastAPI()
        app.include_router(router, prefix="/api")
        with patch("app.api.routes.knowledge.ingest_path",
                   return_value=_outcome("Beleg.pdf", kind="document")) as reader:
            TestClient(app).post(
                "/api/knowledge/projects/muster-gmbh/upload",
                files={"file": ("Beleg.pdf", b"%PDF", "application/pdf")},
                data={"client_id": "M-42", "fiscal_year": "2024",
                      "doc_category": "Steuerbescheid", "notes": "vorläufig"},
            )
        metadata = reader.call_args.kwargs["metadata"]
        self.assertEqual(metadata["client_id"], "M-42")
        self.assertEqual(metadata["doc_category"], "Steuerbescheid")


if __name__ == "__main__":
    unittest.main()
