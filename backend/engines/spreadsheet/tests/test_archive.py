"""5.11a — the index must stop being the only record of what was ingested.

Of 91 source paths in the live index, 35 no longer exist on disk: the app read
files it never kept a copy of. Every one of those is a document the user can no
longer produce, and a re-chunking or re-index pass cannot bring them back —
which is why this lands BEFORE 3.5 rather than after it.

The rule these tests pin down is deliberately blunt: if the copy cannot be
made, the file is NOT ingested. Ingesting anyway is how the hole was dug.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.core import archive, central_db


class _ArchiveCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db = self.root / "localki.sqlite3"
        central_db.run_migrations(self.db, app_build="test")

        patch = mock.patch.object(archive, "db_path", return_value=self.db)
        patch.start()
        self.addCleanup(patch.stop)
        home = mock.patch.object(archive, "app_home", return_value=self.root)
        home.start()
        self.addCleanup(home.stop)

        self.quelle = self.root / "eingang"
        self.quelle.mkdir()

    def datei(self, name="rechnung.pdf", inhalt=b"%PDF-1.4 Telekom 1.234,56") -> Path:
        pfad = self.quelle / name
        pfad.write_bytes(inhalt)
        return pfad


class TestTheCopyItself(_ArchiveCase):
    def test_an_ingested_file_survives_the_original_being_deleted(self):
        """The whole point. Everything else here is detail."""
        original = self.datei()
        eintrag = archive.archive_source("muster-gmbh", original, "rechnung.pdf")
        original.unlink()

        kopie = self.root / eintrag.vault_relpath
        self.assertTrue(kopie.is_file())
        self.assertEqual(b"%PDF-1.4 Telekom 1.234,56", kopie.read_bytes())

    def test_the_copy_lives_under_that_mandant_and_no_other(self):
        eintrag = archive.archive_source("muster-gmbh", self.datei(), "rechnung.pdf")
        self.assertIn("Mandanten/muster-gmbh/", eintrag.vault_relpath.replace("\\", "/"))

    def test_the_same_bytes_twice_are_stored_once(self):
        """Content-addressed: the second arrival costs no disk and no row."""
        erst = archive.archive_source("muster-gmbh", self.datei(), "rechnung.pdf")
        zweit = archive.archive_source("muster-gmbh", self.datei(), "rechnung.pdf")
        self.assertEqual(erst.sha256, zweit.sha256)
        self.assertEqual(erst.vault_relpath, zweit.vault_relpath)
        self.assertFalse(erst.dedupliziert)
        self.assertTrue(zweit.dedupliziert)

    def test_two_mandanten_with_identical_bytes_keep_separate_copies(self):
        """One Mandant deleting a document must never remove another's."""
        eins = archive.archive_source("muster-gmbh", self.datei("a.pdf"), "a.pdf")
        zwei = archive.archive_source("andere-gmbh", self.datei("b.pdf"), "b.pdf")
        self.assertEqual(eins.sha256, zwei.sha256)
        self.assertNotEqual(eins.vault_relpath, zwei.vault_relpath)

    def test_different_bytes_under_one_filename_are_both_kept(self):
        """A corrected invoice must not silently overwrite the first one."""
        erst = archive.archive_source(
            "muster-gmbh", self.datei("re.pdf", b"erste Fassung"), "re.pdf")
        zweit = archive.archive_source(
            "muster-gmbh", self.datei("re.pdf", b"zweite Fassung"), "re.pdf")
        self.assertNotEqual(erst.vault_relpath, zweit.vault_relpath)
        self.assertTrue((self.root / erst.vault_relpath).is_file())
        self.assertTrue((self.root / zweit.vault_relpath).is_file())

    def test_a_partial_copy_is_never_left_behind_as_though_it_were_whole(self):
        """Interrupted mid-copy, the archive must hold nothing rather than half."""
        original = self.datei()
        with mock.patch.object(archive.shutil, "copyfile",
                               side_effect=OSError("Datenträger voll")):
            with self.assertRaises(archive.ArchiveError):
                archive.archive_source("muster-gmbh", original, "rechnung.pdf")
        archiv = self.root / "Mandanten" / "muster-gmbh" / "Archiv"
        vorhanden = list(archiv.rglob("*")) if archiv.exists() else []
        self.assertEqual([], [p for p in vorhanden if p.is_file()])


class TestTheRecord(_ArchiveCase):
    def rows(self):
        conn = central_db.connect(self.db)
        try:
            return conn.execute(
                "SELECT sha256, original_filename, byte_size, vault_relpath,"
                " active_state FROM source_versions ORDER BY created_at"
            ).fetchall()
        finally:
            conn.close()

    def test_the_hash_and_the_original_name_are_recorded(self):
        eintrag = archive.archive_source("muster-gmbh", self.datei(), "rechnung.pdf")
        (row,) = self.rows()
        self.assertEqual(eintrag.sha256, row[0])
        self.assertEqual("rechnung.pdf", row[1])
        self.assertEqual(25, row[2])
        self.assertEqual("ACTIVE", row[4])

    def test_re_ingesting_the_same_bytes_does_not_write_a_second_row(self):
        archive.archive_source("muster-gmbh", self.datei("a.pdf"), "rechnung.pdf")
        archive.archive_source("muster-gmbh", self.datei("b.pdf"), "rechnung.pdf")
        self.assertEqual(1, len(self.rows()))

    def test_a_corrected_file_under_the_same_name_adds_a_row_rather_than_editing_one(self):
        """Which of the two is current is 5.6's question. Keeping both is this one's."""
        archive.archive_source(
            "muster-gmbh", self.datei("re.pdf", b"erste Fassung"), "re.pdf")
        archive.archive_source(
            "muster-gmbh", self.datei("re.pdf", b"zweite Fassung"), "re.pdf")
        self.assertEqual(2, len(self.rows()))

    def test_the_archived_copy_can_be_found_again_from_the_original_name(self):
        archive.archive_source("muster-gmbh", self.datei(), "rechnung.pdf")
        gefunden = archive.find_source("muster-gmbh", "rechnung.pdf")
        self.assertIsNotNone(gefunden)
        self.assertTrue((self.root / gefunden.vault_relpath).is_file())

    def test_an_unknown_name_is_a_none_rather_than_an_exception(self):
        self.assertIsNone(archive.find_source("muster-gmbh", "gibtsnicht.pdf"))


if __name__ == "__main__":
    unittest.main()
