"""One append-only audit row per tool call (central_db audit_events, 3.1)."""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path

from app.core.central_db import record_audit_event
from app.core.config import settings

logger = logging.getLogger(__name__)


def new_turn_id() -> str:
    return uuid.uuid4().hex


def _db_path() -> Path:
    return Path(settings.central_db_path)


def record_tool_call(
    turn_id: str,
    project_id: str,
    tool: str,
    args: dict,
    result: str,
    detail: str = "",
) -> None:
    """Never raises: an audit write must not be able to kill an answer."""
    try:
        payload = json.dumps({"args": args, "detail": detail}, ensure_ascii=False)[:4000]
        record_audit_event(
            _db_path(),
            actor="harness",
            action=f"tool.{tool}",
            object_type="harness_turn",
            object_id=turn_id,
            client_id=project_id,
            result=result,
            detail=payload,
        )
    except Exception:
        logger.exception("Audit-Eintrag fehlgeschlagen (Turn %s, Werkzeug %s)", turn_id, tool)
