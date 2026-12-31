"""Ingestion must never surface a raw third-party exception (industrial robustness).

The user drags files in herself. The ordinary mistakes — a half-finished download, a
file still open in Excel, a PDF renamed .xlsx, a zero-byte placeholder — must end
in a German refusal she can act on, never in an English library traceback.

Found 2026-07-30: four such inputs raised
``CalamineError: Cannot detect file format`` straight through
``discover_schema``. These tests pin the refusal.

Fully offline: Ollama and Chroma are patched out.
"""

from __future__ import annotations

import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import Workbook

from engines.spreadsheet import engine_config, snapshot


class HostileWorkbookInputTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        engine_config.reset_configuration()
        self.addCleanup(engine_config.reset_configuration)
        engine_config.configure(
            engine_db_path=str(self.tmp / "store.sqlite3"),
            engine_chroma_dir=str(self.tmp / "chroma"),
            engine_log_dir=str(self.tmp / "logs"),
        )

    def _ingest(self, path: Path) -> dict:
        with (
            patch.object(snapshot, "ollama_available", return_value=False),
            patch.object(snapshot, "get_chroma_client", side_effect=RuntimeError("offline test")),
        ):
            return snapshot.discover_schema(str(path))

    def _assert_german_refusal(self, path: Path, *, expect: str) -> None:
        with self.assertRaises(ValueError) as ctx:
            self._ingest(path)
        message = str(ctx.exception)
        self.assertIn(expect, message.casefold())
        self.assertIn(path.name, message)
        # The raw library wording must not reach the user.
        self.assertNotIn("cannot detect file format", message.casefold())

    # -- unreadable files must refuse in German -----------------------------

    def test_zero_byte_file(self) -> None:
        path = self.tmp / "leerdatei.xlsx"
        path.write_bytes(b"")
        self._assert_german_refusal(path, expect="leer")

    def test_truncated_workbook(self) -> None:
        good = self.tmp / "vollstaendig.xlsx"
        wb = Workbook(); ws = wb.active; ws.append(["Posten", "Betrag"]); ws.append(["Miete", 1200])
        wb.save(good); wb.close()
        broken = self.tmp / "abgeschnitten.xlsx"
        payload = good.read_bytes()
        broken.write_bytes(payload[: len(payload) // 2])
        self._assert_german_refusal(broken, expect="arbeitsmappe")

    def test_text_file_renamed_to_xlsx(self) -> None:
        path = self.tmp / "textdatei.xlsx"
        path.write_text("Das ist eine Textdatei.", encoding="utf-8")
        self._assert_german_refusal(path, expect="arbeitsmappe")

    def test_zip_that_is_not_a_workbook(self) -> None:
        path = self.tmp / "falscherzip.xlsx"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("hello.txt", "not a workbook")
        self._assert_german_refusal(path, expect="arbeitsmappe")

    # -- awkward but legitimate workbooks must still ingest ------------------

    def test_formula_error_cells_do_not_break_ingest(self) -> None:
        path = self.tmp / "fehlerformeln.xlsx"
        wb = Workbook(); ws = wb.active; ws.title = "Fehler"
        ws.append(["Posten", "Betrag"])
        ws.append(["A", "=1/0"])
        ws.append(["B", "=NA()"])
        wb.save(path); wb.close()
        summary = self._ingest(path)
        self.assertEqual(summary.get("incomplete_sheets"), {})
        self.assertGreaterEqual(summary["total_rows"], 1)

    def test_many_columns_do_not_break_ingest(self) -> None:
        path = self.tmp / "breit.xlsx"
        wb = Workbook(); ws = wb.active; ws.title = "Breit"
        ws.append([f"Spalte_{i}" for i in range(1, 301)])
        for row in range(3):
            ws.append([row * i for i in range(1, 301)])
        wb.save(path); wb.close()
        summary = self._ingest(path)
        self.assertEqual(summary.get("incomplete_sheets"), {})

    def test_duplicate_column_headers_do_not_break_ingest(self) -> None:
        path = self.tmp / "doppeltekopfzeilen.xlsx"
        wb = Workbook(); ws = wb.active; ws.title = "Doppelt"
        ws.append(["Betrag", "Betrag", "Betrag"])
        ws.append([1, 2, 3])
        wb.save(path); wb.close()
        summary = self._ingest(path)
        self.assertEqual(summary.get("incomplete_sheets"), {})

    def test_empty_sheet_refuses_clearly(self) -> None:
        """Pre-existing behaviour — pinned so the new guard cannot mask it."""
        path = self.tmp / "leer.xlsx"
        wb = Workbook(); wb.active.title = "Leer"; wb.save(path); wb.close()
        with self.assertRaises(ValueError) as ctx:
            self._ingest(path)
        self.assertIn("keine verwertbaren", str(ctx.exception).casefold())


if __name__ == "__main__":
    unittest.main()
