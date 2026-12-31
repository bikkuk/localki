"""Phase 5.2: the Mandant folder (spec §4).

Nothing is deleted, ever (PROJECT.md §5.11). A read file moves to Eingelesen/,
an unreadable one to Nicht-lesbar/ with a .grund.txt, a name collision gets
" (2)". Files are claimed by rename before being read, so two scans cannot
take the same one. Every test here runs against a throwaway app home.
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.intake import IntakeOutcome
from app.harness.facts import FactStore
from app.harness.registry import ToolContext


def _outcome(name: str, status: str = "OK") -> IntakeOutcome:
    return IntakeOutcome(
        kind="spreadsheet", file_name=name, status=status,
        text_de=f"{name} eingelesen.", trace_de=f"{name} eingelesen",
        tick="ok" if status != "REFUSED" else "warn",
        warnings=[] if status != "REFUSED" else ["Datei nicht lesbar."],
    )


class ScanTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "app-home"

        from app.core.config import settings
        self._old_home = settings.app_home
        settings.app_home = self.home
        self.addCleanup(setattr, settings, "app_home", self._old_home)

        os.environ["LOCALKI_INTAKE_SETTLE_SECONDS"] = "0"
        self.addCleanup(os.environ.pop, "LOCALKI_INTAKE_SETTLE_SECONDS", None)

        self.ctx = ToolContext(project_id="muster-gmbh", store=FactStore())

    def drop(self, name: str, content: bytes = b"x") -> Path:
        from app.harness.intake_scan import eingang_dir

        path = eingang_dir("muster-gmbh") / name
        path.write_bytes(content)
        return path

    def root(self) -> Path:
        from app.harness.intake_scan import mandant_root

        return mandant_root("muster-gmbh")


class FolderLayoutTest(ScanTestBase):
    def test_the_folder_is_under_app_home_and_named_for_the_mandant(self):
        from app.harness.intake_scan import eingang_dir

        folder = eingang_dir("muster-gmbh")
        self.assertEqual(folder, self.home / "Mandanten" / "muster-gmbh" / "Eingang")
        self.assertTrue(folder.is_dir())

    def test_an_invalid_mandant_id_is_refused(self):
        from fastapi import HTTPException

        from app.harness.intake_scan import eingang_dir

        with self.assertRaises(HTTPException):
            eingang_dir("../../etc")

    def test_pending_lists_names_only_and_ignores_the_claim_directory(self):
        from app.harness.intake_scan import ARBEIT, eingang_dir, pending_files

        self.drop("b.xlsx")
        self.drop("a.pdf")
        (eingang_dir("muster-gmbh") / ARBEIT).mkdir(exist_ok=True)
        self.assertEqual(pending_files("muster-gmbh"), ["a.pdf", "b.xlsx"])


class StoreIncomingTest(ScanTestBase):
    def test_a_dropped_file_lands_in_eingang(self):
        from app.harness.intake_scan import eingang_dir, store_incoming

        name = store_incoming("muster-gmbh", "Umsatz.xlsx", b"data")
        self.assertEqual(name, "Umsatz.xlsx")
        self.assertEqual((eingang_dir("muster-gmbh") / name).read_bytes(), b"data")

    def test_a_second_drop_of_the_same_name_never_overwrites(self):
        from app.harness.intake_scan import store_incoming

        store_incoming("muster-gmbh", "Umsatz.xlsx", b"first")
        second = store_incoming("muster-gmbh", "Umsatz.xlsx", b"second")
        self.assertEqual(second, "Umsatz (2).xlsx")

    def test_a_path_in_the_filename_is_stripped(self):
        from app.harness.intake_scan import eingang_dir, store_incoming

        name = store_incoming("muster-gmbh", r"..\..\evil.xlsx", b"x")
        self.assertEqual(name, "evil.xlsx")
        self.assertTrue((eingang_dir("muster-gmbh") / "evil.xlsx").exists())

    def test_an_empty_filename_is_refused(self):
        from app.harness.intake_scan import store_incoming

        with self.assertRaises(ValueError):
            store_incoming("muster-gmbh", "   ", b"x")


class ScanTest(ScanTestBase):
    def _run(self, ready=None):
        from app.harness.intake_scan import scan_and_ingest

        return list(scan_and_ingest("muster-gmbh", self.ctx, ready=ready))

    def test_a_read_file_moves_to_eingelesen_and_is_gone_from_eingang(self):
        from app.harness.intake_scan import eingang_dir

        self.drop("Umsatz.xlsx")
        with patch("app.harness.tools.ingest_path", return_value=_outcome("Umsatz.xlsx")):
            outcomes = self._run()
        self.assertEqual([o.file_name for o in outcomes], ["Umsatz.xlsx"])
        self.assertFalse((eingang_dir("muster-gmbh") / "Umsatz.xlsx").exists())
        self.assertTrue((self.root() / "Eingelesen" / "Umsatz.xlsx").exists())

    def test_an_unreadable_file_moves_to_nicht_lesbar_with_a_reason_note(self):
        self.drop("kaputt.xlsx")
        with patch("app.harness.tools.ingest_path",
                   return_value=_outcome("kaputt.xlsx", status="REFUSED")):
            self._run()
        moved = self.root() / "Nicht-lesbar" / "kaputt.xlsx"
        self.assertTrue(moved.exists())
        note = moved.with_name("kaputt.xlsx.grund.txt")
        self.assertTrue(note.exists())
        self.assertIn("Datei nicht lesbar.", note.read_text(encoding="utf-8"))

    def test_a_name_collision_in_eingelesen_appends_a_counter_and_never_overwrites(self):
        (self.root() / "Eingelesen").mkdir(parents=True, exist_ok=True)
        (self.root() / "Eingelesen" / "Umsatz.xlsx").write_bytes(b"older")
        self.drop("Umsatz.xlsx", b"newer")
        with patch("app.harness.tools.ingest_path", return_value=_outcome("Umsatz.xlsx")):
            self._run()
        self.assertEqual((self.root() / "Eingelesen" / "Umsatz.xlsx").read_bytes(), b"older")
        self.assertEqual((self.root() / "Eingelesen" / "Umsatz (2).xlsx").read_bytes(), b"newer")

    def test_nothing_is_ever_deleted(self):
        self.drop("a.xlsx")
        self.drop("b.zip")
        with patch("app.harness.tools.ingest_path", side_effect=[
            _outcome("a.xlsx"), _outcome("b.zip", status="REFUSED"),
        ]):
            self._run()
        survivors = {p.name for p in self.root().rglob("*") if p.is_file()}
        self.assertIn("a.xlsx", survivors)
        self.assertIn("b.zip", survivors)

    def test_a_file_still_settling_is_skipped_and_stays_in_eingang(self):
        from app.harness.intake_scan import eingang_dir

        os.environ["LOCALKI_INTAKE_SETTLE_SECONDS"] = "3600"
        self.drop("frisch.xlsx")
        with patch("app.harness.tools.ingest_path", return_value=_outcome("frisch.xlsx")) as reader:
            outcomes = self._run()
        self.assertEqual(outcomes, [])
        reader.assert_not_called()
        self.assertTrue((eingang_dir("muster-gmbh") / "frisch.xlsx").exists())

    def test_a_ready_name_bypasses_the_settle_window(self):
        os.environ["LOCALKI_INTAKE_SETTLE_SECONDS"] = "3600"
        self.drop("gerade-abgelegt.xlsx")
        with patch("app.harness.tools.ingest_path",
                   return_value=_outcome("gerade-abgelegt.xlsx")):
            outcomes = self._run(ready={"gerade-abgelegt.xlsx"})
        self.assertEqual([o.file_name for o in outcomes], ["gerade-abgelegt.xlsx"])

    def test_a_leftover_in_the_claim_directory_is_returned_to_eingang(self):
        from app.harness.intake_scan import ARBEIT, eingang_dir

        arbeit = eingang_dir("muster-gmbh") / ARBEIT
        arbeit.mkdir(parents=True, exist_ok=True)
        (arbeit / "abgestuerzt.xlsx").write_bytes(b"x")
        with patch("app.harness.tools.ingest_path", return_value=_outcome("abgestuerzt.xlsx")):
            outcomes = self._run()
        self.assertEqual([o.file_name for o in outcomes], ["abgestuerzt.xlsx"])
        self.assertFalse((arbeit / "abgestuerzt.xlsx").exists())

    def test_a_second_concurrent_scan_yields_nothing_rather_than_double_reading(self):
        from app.harness.intake_scan import _project_lock, scan_and_ingest

        self.drop("Umsatz.xlsx")
        lock = _project_lock("muster-gmbh")
        lock.acquire()
        try:
            self.assertEqual(list(scan_and_ingest("muster-gmbh", self.ctx)), [])
        finally:
            lock.release()

    def test_the_model_never_reaches_this_path(self):
        # scan_and_ingest dispatches as caller="user"; if it ever regressed to
        # the default the tool would be refused and nothing would be read.
        self.drop("Umsatz.xlsx")
        with patch("app.harness.tools.ingest_path", return_value=_outcome("Umsatz.xlsx")):
            self.assertEqual(len(self._run()), 1)


if __name__ == "__main__":
    unittest.main()
