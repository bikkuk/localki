from __future__ import annotations
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx

log = logging.getLogger(__name__)


def _data_root() -> Path:
    # Resolved from app settings at call time (trust repair 2.6).
    from app.core.config import settings

    return Path(settings.app_home)

# Blueprint Section 20.1 — lesson extraction prompt (verbatim)
_EXTRACT_SYSTEM = "You are a rule extractor. Return ONLY valid JSON. No explanation."
_EXTRACT_USER_TPL = (
    "Given: WRONG ANSWER: {wrong}. CORRECTION: {text}. "
    "Extract a reusable correction rule as JSON: "
    '{{"rule": str, "applies_when": str, "priority": int 1-3}}. '
    "Return ONLY valid JSON. No explanation."
)


def _extract_rule(project_id: str, wrong_answer: str, correction_text: str) -> None:
    """Call Qwen to extract a correction rule and store it in learning.db.

    Runs in a daemon thread — never blocks the correction save response.
    """
    try:
        # Endpoint/model from app settings — single source of truth (2.5)
        from app.core.config import settings
        from app.core.ollama_guard import think_field, with_num_ctx

        user_msg = _EXTRACT_USER_TPL.format(wrong=wrong_answer, text=correction_text)
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(
                f"{settings.ollama_base_url.rstrip('/')}/api/chat",
                json={
                    "model": settings.ollama_chat_model,
                    "stream": False,
                    # Explicit window (ollama_guard rule 1); it used to send
                    # none and get whatever the server picked.
                    "options": with_num_ctx({}, settings.ollama_num_ctx),
                    **think_field(),
                    "messages": [
                        {"role": "system", "content": _EXTRACT_SYSTEM},
                        {"role": "user", "content": user_msg},
                    ],
                },
            )
            resp.raise_for_status()
        content = resp.json()["message"]["content"].strip()
        # Strip markdown code fences if the model wraps the JSON
        if content.startswith("```"):
            parts = content.split("```")
            content = parts[1] if len(parts) > 1 else content
            if content.startswith("json"):
                content = content[4:]
        rule_data = json.loads(content.strip())
        rule = str(rule_data.get("rule", ""))
        applies_when = str(rule_data.get("applies_when", ""))
        priority = int(rule_data.get("priority", 1))
        from core.ai_core.memory.learning_db import insert_correction
        insert_correction(
            project_id=project_id,
            wrong_answer=wrong_answer,
            correction_text=correction_text,
            rule=rule,
            applies_when=applies_when,
            priority=priority,
        )
        # 5.5: the same rule, offered to the layer the AGENTIC harness reads.
        # This store keeps its own callers unchanged (spec D12) — it is
        # wrapped, not replaced. record_from_correction never raises and
        # refuses anything carrying a money figure.
        from app.learn.preferences import record_from_correction
        record_from_correction(
            project_id=project_id,
            rule=rule,
            applies_when=applies_when,
            source_ref=f"korrektur:{project_id}",
            priority=priority,
        )
    except Exception:
        log.exception("_extract_rule: failed")


def save_correction(
    project_id: str,
    message_id: str,
    original_answer: str,
    correction_text: str,
    query: str,
) -> str:
    record_id = str(uuid4())
    record = {
        "id": record_id,
        "project_id": project_id,
        "message_id": message_id,
        "query": query,
        "original_answer": original_answer,
        "correction_text": correction_text,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": "pending",
    }
    try:
        dest = _data_root() / "corrections"
        dest.mkdir(parents=True, exist_ok=True)
        with open(dest / f"{project_id}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        log.exception("correction_store: failed to save correction")

    if correction_text and correction_text.strip():
        threading.Thread(
            target=_extract_rule,
            args=(project_id, original_answer, correction_text),
            daemon=True,
        ).start()

    return record_id


def list_corrections(project_id: str) -> list[dict]:
    path = _data_root() / "corrections" / f"{project_id}.jsonl"
    if not path.exists():
        return []
    records: list[dict] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        records.append(json.loads(line))
                    except Exception:
                        continue
    except Exception:
        log.exception("correction_store: failed to read corrections")
        return []
    return list(reversed(records))


def save_signal(
    project_id: str,
    message_id: str,
    query: str,
    signal: str,
) -> None:
    record = {
        "id": str(uuid4()),
        "project_id": project_id,
        "message_id": message_id,
        "query": query,
        "signal": signal,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    try:
        dest = _data_root() / "signals"
        dest.mkdir(parents=True, exist_ok=True)
        with open(dest / f"{project_id}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        log.exception("correction_store: failed to save signal")
