"""One Mandant folder in, a stream of IntakeOutcomes out.

Nothing here deletes anything (PROJECT.md §5.11, 10-year Aufbewahrungspflicht):
a file that was read moves to Eingelesen/, one that could not be read moves to
Nicht-lesbar/ next to a .grund.txt note, and a name collision gets " (2)".

A scan claims a file by renaming it into Eingang/.arbeit/ before reading it,
so a crash leaves the file findable rather than half-ingested, and two scans
cannot take the same one. The per-project lock is non-blocking on purpose: a
second scan arriving mid-read should do nothing, not queue behind minutes of
engine work.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.core.config import settings
from app.core.intake import IntakeOutcome, classify
from app.core.user_errors import user_safe
from app.harness.registry import ToolContext, dispatch

logger = logging.getLogger(__name__)

EINGANG = "Eingang"
ARBEIT = ".arbeit"
EINGELESEN = "Eingelesen"
NICHT_LESBAR = "Nicht-lesbar"

_DEFAULT_SETTLE_SECONDS = 2.0

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


# ── paths ─────────────────────────────────────────────────────────────────────


def mandant_root(project_id: str) -> Path:
    """<app_home>/Mandanten/<mandant> — a folder the user opens in Explorer, not
    app internals. 5.6 (git history) and 5.11a (retained copies) will live here."""
    from app.api.routes.spreadsheet import _safe_project_id

    return Path(settings.app_home) / "Mandanten" / _safe_project_id(project_id)


def eingang_dir(project_id: str) -> Path:
    path = mandant_root(project_id) / EINGANG
    path.mkdir(parents=True, exist_ok=True)
    return path


def _unique_target(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / name
    if not candidate.exists():
        return candidate
    stem, suffix = Path(name).stem, Path(name).suffix
    for counter in range(2, 1000):
        candidate = folder / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Zu viele gleichnamige Dateien: {name}")


# ── the cheap peek ────────────────────────────────────────────────────────────


def pending_files(project_id: str) -> list[str]:
    """Names only. No engine, no database, no lock — safe to call on focus."""
    return sorted(
        entry.name
        for entry in eingang_dir(project_id).iterdir()
        if entry.is_file() and not entry.name.startswith(".")
    )


# ── the chat drop ─────────────────────────────────────────────────────────────


def store_incoming(project_id: str, file_name: str, content: bytes) -> str:
    """Write a dropped file into this Mandant's Eingang. Reads nothing.

    From here the chat drop is indistinguishable from a file the user copied into
    the folder herself — which is the whole point of 5.2.
    """
    safe_name = Path(str(file_name or "")).name.strip()
    if not safe_name or safe_name.startswith("."):
        raise ValueError("Ungültiger Dateiname.")
    target = _unique_target(eingang_dir(project_id), safe_name)
    target.write_bytes(content)
    return target.name


# ── the scan ──────────────────────────────────────────────────────────────────


def _settle_seconds() -> float:
    raw = os.environ.get("LOCALKI_INTAKE_SETTLE_SECONDS")
    if raw is None:
        return _DEFAULT_SETTLE_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return _DEFAULT_SETTLE_SECONDS


def _project_lock(project_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(project_id, threading.Lock())


def _recover_arbeit(project_id: str) -> None:
    """A file in .arbeit/ is a crash leftover — put it back in Eingang/."""
    arbeit = eingang_dir(project_id) / ARBEIT
    if not arbeit.exists():
        return
    for entry in sorted(arbeit.iterdir()):
        if not entry.is_file():
            continue
        target = _unique_target(eingang_dir(project_id), entry.name)
        entry.rename(target)
        logger.warning("Angefangene Datei zurueckgelegt: %s", target.name)


def _is_settled(path: Path, settle: float, now: float) -> bool:
    try:
        return (now - path.stat().st_mtime) >= settle
    except OSError:
        return False


def _write_reason(target: Path, outcome: IntakeOutcome) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [target.name, f"Nicht eingelesen am {stamp}.", "", outcome.text_de]
    lines += [f"- {warning}" for warning in outcome.warnings]
    target.with_name(target.name + ".grund.txt").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def _read_claimed(project_id: str, claimed: Path, ctx: ToolContext) -> IntakeOutcome:
    outcome: IntakeOutcome | None = None
    reason = ""
    try:
        result = dispatch(
            "files.ingest",
            {"path": str(claimed), "file_name": claimed.name},
            ctx,
            caller="user",
        )
        outcome = result.outcome
    except Exception as exc:  # a bad file must never end the scan
        logger.exception("Einlesen fehlgeschlagen: %s", claimed.name)
        reason = user_safe(exc, context=f"intake/{project_id}")

    if outcome is None:
        # Either the dispatch raised, or a handler returned no outcome at all.
        # Both mean the file was not read, and both must still move it out of
        # the claim directory — a file stuck in .arbeit/ is invisible to the user.
        outcome = IntakeOutcome(
            kind=classify(claimed.name),
            file_name=claimed.name,
            status="REFUSED",
            text_de=f"„{claimed.name}“ konnte nicht eingelesen werden. {reason}".strip(),
            trace_de=f"{claimed.name}: nicht eingelesen",
            tick="warn",
            warnings=[reason] if reason else [],
        )

    root = mandant_root(project_id)
    if outcome.status == "REFUSED":
        target = _unique_target(root / NICHT_LESBAR, claimed.name)
        claimed.rename(target)
        _write_reason(target, outcome)
    else:
        claimed.rename(_unique_target(root / EINGELESEN, claimed.name))
    return outcome


def scan_and_ingest(
    project_id: str,
    ctx: ToolContext,
    *,
    ready: set[str] | None = None,
) -> Iterator[IntakeOutcome]:
    """Read every settled file in this Mandant's Eingang, one at a time.

    ``ready`` names files the app itself has just finished writing (a chat
    drop). They are complete by construction, so the settle window — which
    exists to catch a copy still in progress — does not apply to them.
    """
    ready = set(ready or ())
    lock = _project_lock(project_id)
    if not lock.acquire(blocking=False):
        logger.info("Eingang wird bereits gelesen (Mandant %s)", project_id)
        return
    try:
        _recover_arbeit(project_id)
        folder = eingang_dir(project_id)
        arbeit = folder / ARBEIT
        arbeit.mkdir(parents=True, exist_ok=True)
        settle, now = _settle_seconds(), time.time()

        for entry in sorted(folder.iterdir()):
            if not entry.is_file() or entry.name.startswith("."):
                continue
            if entry.name not in ready and not _is_settled(entry, settle, now):
                logger.info("Datei noch nicht ruhig, uebersprungen: %s", entry.name)
                continue
            claimed = arbeit / entry.name
            if claimed.exists():
                continue
            try:
                entry.rename(claimed)
            except OSError:
                logger.info("Datei bereits vergeben: %s", entry.name)
                continue
            yield _read_claimed(project_id, claimed, ctx)
    finally:
        lock.release()
