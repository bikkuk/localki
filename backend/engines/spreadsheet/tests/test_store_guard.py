"""The production-store guard must name WHO touched the store.

Background (2026-07-31): the fast suite's guard compared a before/after
filesystem snapshot around the suite subprocess. That answers "did anything
under the configured app home change" — not "did the suite change it". Any
other process writing in the same window (a backend, an ingest script) was
reported as a suite violation, which cost a session chasing a defect that was
never in the suite. It also missed the opposite case: a test that READS the
production store leaks real data into the test's outcome without changing a
single byte, so the snapshot stays clean.

These tests cover the access hook that closes both gaps.
"""

from __future__ import annotations

import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.store_access_hook import install, load_touches


class StoreAccessHookTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "store"
        self.root.mkdir()
        self.log = Path(tmp.name) / "touches.jsonl"
        install(self.root, self.log)
        self.addCleanup(install, None, None)

    def _touches(self):
        return load_touches(self.log)

    def test_reading_a_file_in_the_store_is_recorded_with_the_caller(self):
        target = self.root / "chroma.sqlite3"
        target.write_bytes(b"x")
        install(self.root, self.log)  # ignore the setup write above

        with open(target, "rb") as handle:
            handle.read()

        touches = self._touches()
        self.assertEqual([t.kind for t in touches], ["read"])
        self.assertEqual(Path(touches[0].path), target)
        self.assertTrue(
            any("test_store_guard.py" in frame for frame in touches[0].frames),
            f"der Aufrufer fehlt in der Spur: {touches[0].frames}",
        )

    def test_writing_a_file_in_the_store_is_recorded_as_a_write(self):
        with open(self.root / "neu.txt", "w", encoding="utf-8") as handle:
            handle.write("x")

        self.assertEqual([t.kind for t in self._touches()], ["write"])

    def test_sqlite_connect_is_recorded_although_python_310_has_no_audit_event(self):
        # sqlite3's C layer never raises the "open" audit event, and the
        # "sqlite3.connect" event only exists from 3.12 on — a plain audit
        # hook reports a false negative for every DB in the store.
        path = self.root / "localki.sqlite3"
        sqlite3.connect(str(path)).close()

        kinds = [t.kind for t in self._touches()]
        self.assertIn("connect", kinds)
        connect = next(t for t in self._touches() if t.kind == "connect")
        self.assertIn("localki.sqlite3", connect.path)

    def test_directory_creation_is_recorded_separately_from_file_access(self):
        # Creating the empty storage tree is what every backend boot does;
        # the guard tolerates it and must not confuse it with a file touch.
        (self.root / "chroma").mkdir()

        touches = self._touches()
        self.assertEqual([t.kind for t in touches], ["mkdir"])

    def test_access_outside_the_store_is_not_recorded(self):
        with TemporaryDirectory() as elsewhere:
            with open(Path(elsewhere) / "irrelevant.txt", "w", encoding="utf-8") as handle:
                handle.write("x")
            sqlite3.connect(str(Path(elsewhere) / "irrelevant.sqlite3")).close()

        self.assertEqual(self._touches(), [])

    def test_uninstalling_stops_recording(self):
        install(None, None)
        with open(self.root / "danach.txt", "w", encoding="utf-8") as handle:
            handle.write("x")

        self.assertEqual(self._touches(), [])

    def test_touches_carry_the_pid_so_external_writers_can_be_told_apart(self):
        with open(self.root / "pid.txt", "w", encoding="utf-8") as handle:
            handle.write("x")

        self.assertEqual(self._touches()[0].pid, os.getpid())


if __name__ == "__main__":
    unittest.main()
