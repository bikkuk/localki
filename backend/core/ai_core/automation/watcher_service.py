"""
Standalone folder watcher service.
Runs as a background process. Watches configured folders,
auto-ingests new files, sends Windows toast notifications.
Start with: python -m core.ai_core.automation.watcher_service
"""
from __future__ import annotations
import json
import sys
import time
from pathlib import Path
from datetime import datetime, timezone

from app.core.intake import classify, ingest_path

def _watchlist_path() -> Path:
    # Resolved from app settings at call time (trust repair 2.6).
    from app.core.config import settings

    return Path(settings.app_home) / "watchlist.json"


def _log_path() -> Path:
    from app.core.config import settings

    return Path(settings.app_home) / "watcher.log"


def load_watchlist() -> list[dict]:
    watchlist_path = _watchlist_path()
    if not watchlist_path.exists():
        return []
    return json.loads(watchlist_path.read_text(encoding="utf-8"))


def save_watchlist(entries: list[dict]) -> None:
    watchlist_path = _watchlist_path()
    watchlist_path.parent.mkdir(parents=True, exist_ok=True)
    watchlist_path.write_text(json.dumps(entries, indent=2), encoding="utf-8")


def notify_windows(title: str, message: str) -> None:
    """Send a Windows toast notification. Silent fail on non-Windows."""
    try:
        from winotify import Notification, audio
        toast = Notification(
            app_id="RAG Workstation",
            title=title,
            msg=message,
            duration="short",
        )
        toast.set_audio(audio.Default, loop=False)
        toast.show()
    except Exception:
        pass


def log(message: str) -> None:
    ts = datetime.now(timezone.utc).isoformat()
    line = f"[{ts}] {message}\n"
    try:
        with open(_log_path(), "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def accepts(path: Path) -> bool:
    """Whether the watcher should pick this file up.

    Was ``suffix in SUPPORTED_SUFFIXES``, which excludes .xlsx by design —
    so every workbook that landed in a watched folder was silently dropped.
    ``classify`` is now the single authority (spec §1b).
    """
    return classify(path.name) != "unsupported"


def handle_batch(project_id: str, batch: list[Path]) -> str:
    """Read a settled batch through the shared rule. Returns the log summary."""
    read, failed = [], []
    for file_path in batch:
        try:
            outcome = ingest_path(project_id, file_path, file_path.name)
        except Exception as exc:  # one bad file must not end the batch
            failed.append(f"{file_path.name}: {exc}")
            continue
        if outcome.status == "REFUSED":
            failed.append(f"{file_path.name}: {outcome.text_de}")
        elif outcome.status != "SKIPPED":
            read.append(file_path.name)
    summary = f"{len(read)} Datei(en) in '{project_id}' eingelesen"
    if read:
        summary += ": " + ", ".join(read)
    if failed:
        summary += f" — {len(failed)} Fehler: " + "; ".join(failed)
    return summary


def start_watchers() -> None:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler, FileCreatedEvent

    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

    class BatchHandler(FileSystemEventHandler):
        def __init__(self, project_id: str, folder_label: str):
            self.project_id = project_id
            self.folder_label = folder_label
            self._pending: list[Path] = []
            self._last_event = time.time()

        def on_created(self, event: FileCreatedEvent):
            if event.is_directory:
                return
            fp = Path(event.src_path)
            if not accepts(fp):
                return
            self._pending.append(fp)
            self._last_event = time.time()

        def flush_if_idle(self) -> None:
            if not self._pending:
                return
            if time.time() - self._last_event < 10:
                return
            batch = self._pending.copy()
            self._pending.clear()
            summary = handle_batch(self.project_id, batch)
            log(summary)
            notify_windows(title="RAG Workstation — Neue Dateien", message=summary)

    watchlist = load_watchlist()
    if not watchlist:
        log("No watchlist entries. Add folders via the app Settings tab.")
        return

    observer = Observer()
    handlers: list[BatchHandler] = []

    for entry in watchlist:
        folder = Path(entry["folder_path"])
        if not folder.exists():
            log(f"Skipping missing folder: {folder}")
            continue
        handler = BatchHandler(
            project_id=entry["project_id"],
            folder_label=entry.get("label", folder.name),
        )
        observer.schedule(handler, str(folder), recursive=True)
        handlers.append(handler)
        log(f"Watching: {folder} -> project '{entry['project_id']}'")

    observer.start()
    log("Watcher service started.")
    notify_windows("RAG Workstation", "Folder watcher is running.")

    try:
        while True:
            time.sleep(2)
            for h in handlers:
                h.flush_if_idle()
    except KeyboardInterrupt:
        observer.stop()
    observer.join()
    log("Watcher service stopped.")


if __name__ == "__main__":
    start_watchers()
