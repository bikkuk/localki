from __future__ import annotations
import json
from pathlib import Path
from filelock import FileLock

_LOCK_TIMEOUT = 10  # seconds



def _index_path(data_dir: Path) -> Path:
    return data_dir / "projects.json"


def _lock_path(data_dir: Path) -> Path:
    return data_dir / "projects.json.lock"


def get_context_card(project_id: str, data_dir: Path) -> dict:
    """Return the context_card dict for project_id, or {} if not set."""
    idx = _index_path(data_dir)
    if not idx.exists():
        return {}
    with FileLock(str(_lock_path(data_dir)), timeout=_LOCK_TIMEOUT):
        index = json.loads(idx.read_text(encoding="utf-8"))
    return index.get(project_id, {}).get("context_card", {})


def update_context_card(project_id: str, data_dir: Path, card: dict) -> dict:
    """Replace context_card for project_id with card. Returns the stored card."""
    idx = _index_path(data_dir)
    with FileLock(str(_lock_path(data_dir)), timeout=_LOCK_TIMEOUT):
        index: dict = {}
        if idx.exists():
            index = json.loads(idx.read_text(encoding="utf-8"))
        if project_id not in index:
            raise KeyError(f"Project '{project_id}' not found")
        index[project_id]["context_card"] = card
        idx.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    return card
