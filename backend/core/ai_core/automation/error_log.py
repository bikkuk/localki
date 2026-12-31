from __future__ import annotations
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

def _errors_dir() -> Path:
    # Resolved from app settings at call time (trust repair 2.6).
    from app.core.config import settings

    return Path(settings.app_home) / "errors"


def log_ingest_error(project_id: str, filename: str, error: str) -> None:
    try:
        errors_dir = _errors_dir()
        errors_dir.mkdir(parents=True, exist_ok=True)
        log_file = errors_dir / f"{project_id}.jsonl"
        record = {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "filename": filename,
            "error": error,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "acknowledged": False,
        }
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass


def get_ingest_errors(project_id: str, unacknowledged_only: bool = True) -> list[dict]:
    log_file = _errors_dir() / f"{project_id}.jsonl"
    if not log_file.exists():
        return []
    records: list[dict] = []
    try:
        with open(log_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    if not unacknowledged_only or not record.get("acknowledged", False):
                        records.append(record)
                except Exception:
                    continue
    except Exception:
        return []
    return list(reversed(records))


def acknowledge_errors(project_id: str) -> None:
    log_file = _errors_dir() / f"{project_id}.jsonl"
    if not log_file.exists():
        return
    try:
        records: list[dict] = []
        with open(log_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                    record["acknowledged"] = True
                    records.append(record)
                except Exception:
                    continue
        with open(log_file, "w", encoding="utf-8") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")
    except Exception:
        pass
