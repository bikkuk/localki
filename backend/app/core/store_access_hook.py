"""Records every access to the production store, with the caller's stack.

TEST/DIAGNOSTIC TOOLING — the app never installs this. `run_fast_suite.py`
installs it inside the suite subprocess so the 2.6 guarantee can be stated as
"no test touched the production store" instead of "nothing under the store
changed while the suite happened to be running". The difference is not
academic: on 2026-07-30 a backend running against the live store was reported
as a suite violation and a session was spent looking for the test that did it.

Two things a plain `sys.addaudithook` cannot see on Python 3.10, both of which
matter here:
  - sqlite3 opens its database through its own C layer, so no "open" event is
    ever raised for `localki.sqlite3` or `chroma.sqlite3`;
  - the "sqlite3.connect" audit event only exists from Python 3.12 on.
`sqlite3.connect` is therefore wrapped, not audited.

Reads are recorded as well as writes. A test that reads the production store
leaks real data into its outcome while leaving the bytes untouched, so the
snapshot-based half of the guard is blind to exactly the case that makes a
test lie about what it proves.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

_HERE = os.path.normcase(os.path.abspath(__file__))

_root: Optional[str] = None
_log_path: Optional[Path] = None
_seen: set = set()
_installed = False
_recording = False

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC


@dataclass
class Touch:
    """One access to the guarded store, deduplicated by caller."""

    kind: str  # "read" | "write" | "connect" | "mkdir" | "remove" | "rename"
    path: str
    mode: str = ""
    pid: int = 0
    frames: list = field(default_factory=list)

    @property
    def is_directory_creation(self) -> bool:
        return self.kind == "mkdir"


def install(root, log_path) -> None:
    """Point the hook at `root`, logging to `log_path`. Pass None to disable.

    Installing resets the log and the dedup state, so each run starts clean.
    """
    global _root, _log_path, _installed, _seen
    _seen = set()
    if root is None or log_path is None:
        _root, _log_path = None, None
        return
    _root = os.path.normcase(os.path.abspath(str(root)))
    _log_path = Path(log_path)
    _log_path.parent.mkdir(parents=True, exist_ok=True)
    _log_path.write_text("", encoding="utf-8")
    if not _installed:
        sys.addaudithook(_audit)
        _wrap_sqlite()
        _installed = True


def load_touches(log_path) -> list:
    """Read back what was recorded. Missing log → nothing was recorded."""
    path = Path(log_path)
    if not path.exists():
        return []
    touches = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        touches.append(Touch(**json.loads(line)))
    return touches


def _under_root(path) -> Optional[str]:
    if _root is None:
        return None
    try:
        text = os.fspath(path)
    except TypeError:
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    if not isinstance(text, str):
        return None
    resolved = os.path.normcase(os.path.abspath(text))
    if resolved == _root or resolved.startswith(_root + os.sep):
        return text
    return None


def _caller_frames() -> list:
    frames = []
    for frame in traceback.extract_stack():
        if os.path.normcase(os.path.abspath(frame.filename)) == _HERE:
            continue
        frames.append(f"{frame.filename}:{frame.lineno} {frame.name}")
    return frames[-16:]


def _record(kind: str, path, mode: str = "") -> None:
    global _recording
    if _log_path is None or _recording:
        return
    text = _under_root(path)
    if text is None:
        return
    frames = _caller_frames()
    key = (kind, os.path.normcase(text), mode, frames[-1] if frames else "")
    if key in _seen:
        return
    _seen.add(key)
    touch = Touch(kind=kind, path=text, mode=mode, pid=os.getpid(), frames=frames)
    _recording = True  # our own write must not re-enter the hook
    try:
        with open(_log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(touch.__dict__, ensure_ascii=False) + "\n")
    finally:
        _recording = False


def _open_kind(mode, flags) -> tuple:
    if isinstance(mode, str) and mode:
        return ("write" if any(char in mode for char in "wxa+") else "read", mode)
    if isinstance(flags, int) and flags & _WRITE_FLAGS:
        return ("write", f"flags={flags}")
    return ("read", "r")


def _audit(event: str, args) -> None:
    if event == "open":
        kind, mode = _open_kind(args[1] if len(args) > 1 else None,
                               args[2] if len(args) > 2 else None)
        _record(kind, args[0], mode)
    elif event == "os.mkdir":
        _record("mkdir", args[0])
    elif event == "os.remove":
        _record("remove", args[0])
    elif event == "os.rename":
        _record("rename", args[0])


def _wrap_sqlite() -> None:
    def _wrapper(real):
        def connect(database, *args, **kwargs):
            _record("connect", _database_path(database))
            return real(database, *args, **kwargs)

        return connect

    sqlite3.connect = _wrapper(sqlite3.connect)
    try:  # chromadb prefers pysqlite3 where it is installed
        import pysqlite3

        pysqlite3.connect = _wrapper(pysqlite3.connect)
    except ImportError:
        pass


def _database_path(database):
    """Strip the `file:...?mode=ro` URI form back to a plain path."""
    if isinstance(database, str) and database.startswith("file:"):
        return database[len("file:"):].split("?", 1)[0]
    return database
