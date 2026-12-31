"""Runs `unittest discover` with the production-store access hook installed.

Invoked only by `run_fast_suite.py`, which passes the store root and the log
path in the environment. Kept separate so the hook is in place before the
first test module is imported.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.store_access_hook import install  # noqa: E402

install(os.environ.get("LOCALKI_STORE_GUARD_ROOT"), os.environ.get("LOCALKI_STORE_GUARD_LOG"))

unittest.main(module=None, argv=["python -m unittest", *sys.argv[1:]])
