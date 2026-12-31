"""Fast-suite runner with production-store guard (trust repair 2.6 acceptance).

Runs the fast engine suite exactly like the documented discovery command and
asserts that the CONFIGURED production store (settings.app_home, including
the central localki.sqlite3 and the uploaded-workbook directory) is untouched
afterwards:
no file created, modified, or deleted; a missing store must still be missing.

The guard has two halves, because either one alone lies:

  1. a before/after filesystem snapshot — catches any writer, including
     non-Python ones, but cannot tell WHO wrote;
  2. an in-process access hook (``app.core.store_access_hook``) installed
     inside the suite subprocess — names the test behind every touch, and
     also catches READS, which the snapshot can never see.

A test that merely reads the production store still leaks real data into its
outcome, so a read is a violation too. And a snapshot change with no matching
write from the suite means another process wrote it — a running backend, an
ingest script — which is not a suite defect and must not be reported as one.
On 2026-07-30 exactly that cost a session (see PROJECT.md 6.24).

Usage (from the repo root):

    backend\\.venv\\Scripts\\python backend\\scripts\\run_fast_suite.py [-v]

Extra arguments are passed through to ``unittest discover``. Exit codes:
suite failures propagate; a suite that touched the production store exits 2
(that is the 2.6 acceptance violation); a store changed by some OTHER process
while the suite ran exits 3 — the guarantee is not violated, it is simply not
measurable until that process is stopped.

Note: resolving the configured paths imports app.core.config, which creates
the standard (empty) storage directories exactly like every backend boot —
directory existence is app behavior, file content is what this guard protects.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
HOOK_RUNNER = BACKEND_ROOT / "scripts" / "_suite_with_store_hook.py"

# Creating the empty storage tree is what every backend boot does; the guard
# has always tolerated it. Every other kind of access is a violation.
TOLERATED_KINDS = {"mkdir"}
WRITING_KINDS = {"write", "remove", "rename"}


def _resolve_production_roots() -> tuple[Path, Path]:
    """Return (app_home, engine_db_path) exactly as the real backend would."""
    sys.path.insert(0, str(BACKEND_ROOT))
    from app.core.config import Settings

    settings = Settings(_env_file=str(BACKEND_ROOT / ".env"))
    return Path(settings.app_home), Path(settings.engine_db_path)


def _snapshot(app_home: Path, engine_db: Path) -> dict[str, tuple[int, int]]:
    """Map every file under the production roots to (size, mtime_ns)."""
    roots = {app_home}
    if not str(engine_db).startswith(str(app_home)):
        roots.add(engine_db.parent)
    snapshot: dict[str, tuple[int, int]] = {}
    for root in roots:
        if not root.exists():
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for filename in filenames:
                file_path = Path(dirpath) / filename
                try:
                    stat = file_path.stat()
                except OSError:
                    continue
                snapshot[str(file_path)] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def _describe_diff(before: dict, after: dict) -> list[str]:
    lines: list[str] = []
    for path in sorted(set(after) - set(before)):
        lines.append(f"  NEU:       {path}")
    for path in sorted(set(before) - set(after)):
        lines.append(f"  GELOESCHT: {path}")
    for path in sorted(set(before) & set(after)):
        if before[path] != after[path]:
            lines.append(f"  GEAENDERT: {path}")
    return lines


def _test_frame(touch) -> str:
    """The deepest frame that belongs to a test — that is the culprit."""
    marker = f"{os.sep}tests{os.sep}"
    for frame in reversed(touch.frames):
        if marker in frame:
            return frame
    return touch.frames[-1] if touch.frames else "(keine Spur)"


def _describe_touches(touches: list) -> list[str]:
    return [
        f"  {touch.kind.upper():<8} {touch.path}\n           durch {_test_frame(touch)}"
        for touch in touches
    ]


def main(argv: list[str]) -> int:
    app_home, engine_db = _resolve_production_roots()
    print(f"Produktions-Store: {app_home}")
    print(f"Engine-DB:         {engine_db} (vorhanden: {engine_db.exists()})")

    sys.path.insert(0, str(BACKEND_ROOT))
    from app.core.store_access_hook import load_touches

    with tempfile.TemporaryDirectory() as workdir:
        access_log = Path(workdir) / "store_touches.jsonl"
        env = dict(os.environ)
        env["LOCALKI_STORE_GUARD_ROOT"] = str(app_home)
        env["LOCALKI_STORE_GUARD_LOG"] = str(access_log)

        before = _snapshot(app_home, engine_db)
        suite = subprocess.run(
            [
                sys.executable,
                str(HOOK_RUNNER),
                "discover",
                "-s",
                "backend/engines/spreadsheet/tests",
                "-t",
                "backend",
                *argv,
            ],
            cwd=str(REPO_ROOT),
            env=env,
        )
        after = _snapshot(app_home, engine_db)
        touches = load_touches(access_log)

    diff = _describe_diff(before, after)
    violations = [touch for touch in touches if touch.kind not in TOLERATED_KINDS]

    if violations:
        print("\nFEHLER: Die Test-Suite hat den Produktions-Store angefasst:")
        print("\n".join(_describe_touches(violations)))
        if diff:
            print("\nGeaenderte Dateien:")
            print("\n".join(diff))
        print("\nJeder Zugriff ist ein Verstoss, auch Lesen: der Test haengt dann"
              "\nan echten Produktionsdaten und beweist nicht mehr, was er behauptet.")
        return suite.returncode or 2

    if diff:
        print("\nWARNUNG: Der Produktions-Store hat sich waehrend des Laufs geaendert,"
              "\naber KEIN Test hat ihn angefasst — ein anderer Prozess war es"
              "\n(laufendes Backend, Ingest- oder Benchmark-Skript):")
        print("\n".join(diff))
        print("\nDie 2.6-Garantie ist damit nicht verletzt, aber auch nicht messbar."
              "\nSchreibenden Prozess beenden und erneut laufen lassen.")
        return suite.returncode or 3

    print("\nProduktions-Store unveraendert, kein Testzugriff (2.6-Garantie erfuellt).")
    return suite.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
