"""Parity test suites ported from App 1 (PROJECT.md Task 1.3).

Suite-wide storage guard (trust repair 2.6): the engine warning log defaults
to a session temp directory for every test in this package, so tests that do
not configure engine paths themselves can never append to the production
``localki.log``. Resolution order is override > env > settings, so tests that
explicitly configure ``engine_log_dir`` (the 2.x acceptance suites) still win.
"""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault(
    "LOCALKI_ENGINE_LOG_DIR",
    os.path.join(tempfile.gettempdir(), "localki-test-logs"),
)


def redirect_archive(case, db, home):
    """Point 5.11a's archive at a throwaway store for one TestCase.

    ``ingest_path`` copies every arriving file into the Mandant's archive
    BEFORE reading it, so as of 5.11a it resolves two more paths: the central
    DB it records the copy in, and the vault root it writes the copy under. A
    test that exercises intake and redirects neither reaches the production
    store, and ``run_fast_suite.py`` correctly refuses that (PROJECT.md §6.24).

    Lives here rather than in each module because five suites need the same two
    lines, and the next one to touch intake will need them too.
    """
    from unittest import mock

    from app.core import archive

    for name, wert in (("db_path", db), ("app_home", home)):
        patch = mock.patch.object(archive, name, return_value=wert)
        patch.start()
        case.addCleanup(patch.stop)
