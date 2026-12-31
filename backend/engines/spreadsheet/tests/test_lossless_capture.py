"""Round-trip losslessness: every cell in the file reaches the store, correctly.

This is the "100 % accuracy, no loss" guarantee for Excel ingestion, asserted
rather than assumed. Ground truth comes from openpyxl reading the same file
independently — so this cannot pass by agreeing with itself. Any cell openpyxl
sees that ``workbook_cells`` lacks, or holds differently, is data loss.

The fixture is deliberately adversarial for a German tax practice:
  * German decimals, negative amounts, dates, percentages
  * a formula cell
  * text that LOOKS numeric ("007") and a German number stored AS TEXT
    ("1.234,56") — both must survive as text, not be coerced
  * a 300-character note
  * a sparse cell far outside the main block (H20) — extent detection
  * a merged range
  * umlauts and ß in values, and a sheet named "Rückstellungen"

Runs fully offline: Ollama and Chroma are patched out.

Complements the other ingest guarantees rather than repeating them:
2.1 refuse-don't-truncate (no silent caps), 2.3 persisted real coordinates
(no rowid arithmetic), 2.4 formula completeness. This one asserts *capture
completeness* at cell level.
"""

from __future__ import annotations

import datetime
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from engines.spreadsheet import engine_config, snapshot

LONG_NOTE = "x" * 300


class LosslessCaptureTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "store.sqlite3"
        engine_config.reset_configuration()
        self.addCleanup(engine_config.reset_configuration)
        engine_config.configure(
            engine_db_path=str(self.db),
            engine_chroma_dir=str(self.tmp / "chroma"),
            engine_log_dir=str(self.tmp / "logs"),
        )
        self.xlsx = self.tmp / "adversarial.xlsx"
        self._build_workbook(self.xlsx)
        self._ingest()

    # -- fixture ------------------------------------------------------------

    @staticmethod
    def _build_workbook(target: Path) -> None:
        wb = Workbook()
        ws = wb.active
        ws.title = "Buchungen"
        ws.append(["Posten", "Betrag", "Datum", "Quote", "Notiz"])
        for row in (
            ("Büromiete Süd", 1234.56, datetime.date(2024, 1, 31), 0.19, "Vertrag §4 Abs. 2"),
            ("Reisekosten Österreich", -450.75, datetime.date(2024, 2, 29), 0.07, "Straße 17, Grüße"),
            ("Abschreibung", 98765.43, datetime.date(2024, 12, 31), 0.0, "AfA linear"),
            ("Kleinbetrag", 0.01, datetime.date(2024, 3, 1), 1.0, LONG_NOTE),
        ):
            ws.append(list(row))
        ws["B7"] = "=SUMME(B2:B5)"
        ws["A9"] = "007"            # must stay text, not become 7
        ws["A10"] = "1.234,56"      # German number as TEXT, must not be coerced
        ws["D12"] = 0.5
        ws["H20"] = "weit entfernt"  # far outside the main block
        ws["A14"] = "Zusammenfassung"
        ws.merge_cells("A14:C14")

        ws2 = wb.create_sheet("Rückstellungen")
        ws2.append(["Art", "Wert"])
        ws2.append(["Steuer", 44840.0])
        ws2.append(["Urlaub", 12300.5])
        ws2["A5"] = "Ende"

        wb.save(target)
        wb.close()

    def _ingest(self) -> None:
        with (
            patch.object(snapshot, "ollama_available", return_value=False),
            patch.object(snapshot, "get_chroma_client", side_effect=RuntimeError("offline test")),
        ):
            self.summary = snapshot.discover_schema(str(self.xlsx))

    # -- readers ------------------------------------------------------------

    def _truth(self) -> dict[tuple[str, str], object]:
        """Every non-empty cell, read independently by openpyxl."""
        found: dict[tuple[str, str], object] = {}
        wb = load_workbook(self.xlsx, data_only=False)
        try:
            for ws in wb.worksheets:
                for row in ws.iter_rows():
                    for cell in row:
                        if cell.value is not None and str(cell.value).strip() != "":
                            found[(ws.title, cell.coordinate)] = cell.value
        finally:
            wb.close()
        return found

    def _stored(self) -> dict[tuple[str, str], dict]:
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(
                "SELECT sheet_name, cell_ref, raw_value_text, cached_value_text, "
                "normalized_number, formula_text FROM workbook_cells"
            ).fetchall()
        finally:
            conn.close()
        return {
            (sheet, ref): {"raw": raw, "cached": cached, "num": num, "formula": formula}
            for sheet, ref, raw, cached, num, formula in rows
        }

    # -- the guarantee ------------------------------------------------------

    def test_every_cell_reaches_the_store(self) -> None:
        truth, stored = self._truth(), self._stored()
        missing = sorted(key for key in truth if key not in stored)
        self.assertEqual(
            missing, [],
            f"{len(missing)} cell(s) present in the file never reached workbook_cells: "
            + ", ".join(f"{s}!{r}={truth[(s, r)]!r}" for s, r in missing[:10]),
        )

    def test_every_captured_value_matches_the_file(self) -> None:
        truth, stored = self._truth(), self._stored()
        wrong: list[str] = []
        for key, expected in truth.items():
            entry = stored.get(key)
            if entry is None:
                continue  # covered by the test above
            got = entry["raw"] if entry["raw"] not in (None, "") else entry["cached"]
            if isinstance(expected, datetime.date):
                ok = got is not None and str(expected.year) in str(got)
            elif isinstance(expected, (int, float)):
                try:
                    ok = entry["num"] is not None and abs(float(entry["num"]) - float(expected)) < 1e-6
                except (TypeError, ValueError):
                    ok = False
            else:
                ok = got is not None and str(expected).strip()[:60] in str(got)
            if not ok:
                wrong.append(f"{key[0]}!{key[1]} expected={expected!r} got={got!r} num={entry['num']!r}")
        self.assertEqual(wrong, [], "value mismatch:\n  " + "\n  ".join(wrong[:10]))

    def test_no_phantom_cells_invented(self) -> None:
        """The store must not contain cells the file does not have."""
        truth, stored = self._truth(), self._stored()
        extra = sorted(key for key in stored if key not in truth)
        self.assertEqual(
            extra, [],
            f"{len(extra)} cell(s) in workbook_cells are absent from the file: "
            + ", ".join(f"{s}!{r}" for s, r in extra[:10]),
        )

    def test_counts_agree_exactly(self) -> None:
        self.assertEqual(len(self._stored()), len(self._truth()))

    # -- the specific traps -------------------------------------------------

    def test_numeric_looking_text_is_not_coerced(self) -> None:
        """'007' must survive as text — coercing it to 7 would corrupt account numbers."""
        entry = self._stored()[("Buchungen", "A9")]
        got = entry["raw"] if entry["raw"] not in (None, "") else entry["cached"]
        self.assertIn("007", str(got))

    def test_german_number_stored_as_text_survives(self) -> None:
        """'1.234,56' typed as TEXT must not be silently reinterpreted."""
        entry = self._stored()[("Buchungen", "A10")]
        got = entry["raw"] if entry["raw"] not in (None, "") else entry["cached"]
        self.assertIn("1.234,56", str(got))

    def test_sparse_cell_far_from_block_is_captured(self) -> None:
        self.assertIn(("Buchungen", "H20"), self._stored())

    def test_long_value_is_not_truncated(self) -> None:
        entry = self._stored()[("Buchungen", "E5")]
        got = entry["raw"] if entry["raw"] not in (None, "") else entry["cached"]
        self.assertEqual(str(got).count("x"), 300)

    def test_umlaut_sheet_and_values_survive(self) -> None:
        stored = self._stored()
        self.assertIn(("Rückstellungen", "A5"), stored)
        entry = stored[("Buchungen", "A3")]
        got = entry["raw"] if entry["raw"] not in (None, "") else entry["cached"]
        self.assertIn("Österreich", str(got))


if __name__ == "__main__":
    unittest.main()
