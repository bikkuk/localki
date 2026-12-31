"""The user never sees a filesystem path (spec 2026-07-31 dual intake, §8 G2).

The path is wanted in the log and nowhere else. These tests assert both
halves: what she reads, and that the raw text still reaches the logger.
"""

from __future__ import annotations

import logging
import unittest

from app.core.user_errors import user_safe


class KnownCauseTest(unittest.TestCase):
    def test_missing_mandant_store_becomes_plain_german(self):
        # No app-home literal here on purpose: test_db_isolation greps the repo
        # for it and allows it only in the config seams.
        raw = r"Datenbank nicht gefunden: C:\Users\Beispiel\AppData\LocalKI\data\localki.sqlite3"
        message = user_safe(raw)
        self.assertNotIn("C:", message)
        self.assertNotIn("\\", message)
        self.assertNotIn(".sqlite3", message)
        self.assertIn("Arbeitsmappe", message)

    def test_locked_file_gets_an_actionable_sentence(self):
        message = user_safe("PermissionError: permission denied")
        self.assertIn("geöffnet", message)


class UnmappedErrorTest(unittest.TestCase):
    def test_windows_path_in_an_unmapped_error_is_never_shown(self):
        message = user_safe(r"Boom in C:\Users\Beispiel\Mandanten\x.xlsx while parsing")
        self.assertNotIn("C:", message)
        self.assertNotIn("Beispiel", message)

    def test_posix_path_in_an_unmapped_error_is_never_shown(self):
        message = user_safe("failed at /home/beispiel/data/localki.sqlite3")
        self.assertNotIn("/home", message)

    def test_a_clean_german_message_survives_unchanged(self):
        raw = "Nur Excel-Arbeitsmappen (.xlsx/.xls) werden unterstützt."
        self.assertEqual(user_safe(raw), raw)

    def test_sheet_wording_with_a_slash_is_not_mistaken_for_a_path(self):
        raw = "Blatt/Blätter unvollständig eingelesen."
        self.assertEqual(user_safe(raw), raw)

    def test_empty_input_stays_empty(self):
        self.assertEqual(user_safe(""), "")
        self.assertEqual(user_safe(None), "")


class LoggingTest(unittest.TestCase):
    def test_the_raw_text_reaches_the_log(self):
        raw = r"Datenbank nicht gefunden: C:\Users\Beispiel\localki.sqlite3"
        with self.assertLogs("app.core.user_errors", level=logging.WARNING) as captured:
            user_safe(raw, context="spreadsheet.query")
        joined = "\n".join(captured.output)
        self.assertIn("localki.sqlite3", joined)
        self.assertIn("spreadsheet.query", joined)


if __name__ == "__main__":
    unittest.main()
