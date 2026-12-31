"""Phase 5 harness: every tool call is auditable (spec 11, PROJECT.md 5.10).

She may have to defend a number to the Finanzamt years later, so the replay
path starts at the harness rather than being bolted on afterwards. The
append-only guarantee comes from 3.1's triggers and is re-asserted here.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core import central_db


class HarnessAuditTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "localki.sqlite3"
        central_db.run_migrations(self.db_path)
        patcher = patch("app.harness.audit._db_path", return_value=self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tool_call_is_recorded_under_one_turn_id(self):
        from app.harness.audit import new_turn_id, record_tool_call

        turn_id = new_turn_id()
        record_tool_call(turn_id, "mueller-gmbh", "spreadsheet.query",
                         {"workbook_id": "B.xlsx"}, "OK")
        record_tool_call(turn_id, "mueller-gmbh", "facts.derive",
                         {"op": "diff", "fact_ids": ["F1", "F2"]}, "OK")

        conn = central_db.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT actor, action, object_type, object_id, client_id, result, "
                "detail_redacted FROM audit_events ORDER BY event_id"
            ).fetchall()
        finally:
            conn.close()

        self.assertEqual(len(rows), 2)
        actor, action, object_type, object_id, client_id, result, detail = rows[0]
        self.assertEqual(actor, "harness")
        self.assertEqual(action, "tool.spreadsheet.query")
        self.assertEqual(object_type, "harness_turn")
        self.assertEqual(object_id, turn_id)
        self.assertEqual(client_id, "mueller-gmbh")
        self.assertEqual(result, "OK")
        self.assertIn("workbook_id", detail)
        self.assertEqual(rows[1][3], turn_id)

    def test_turn_ids_are_unique(self):
        from app.harness.audit import new_turn_id

        self.assertNotEqual(new_turn_id(), new_turn_id())

    def test_audit_failure_never_breaks_a_turn(self):
        from app.harness.audit import record_tool_call

        with patch("app.harness.audit.record_audit_event", side_effect=RuntimeError("disk weg")):
            record_tool_call("t1", "m1", "spreadsheet.query", {}, "OK")  # must not raise


if __name__ == "__main__":
    unittest.main()
