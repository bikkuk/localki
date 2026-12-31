from __future__ import annotations
import json
from datetime import datetime, timezone
from pathlib import Path
from fastapi import APIRouter
from pydantic import BaseModel

from app.core.config import settings

router = APIRouter(prefix="/feedback", tags=["feedback"])


def _corrections_path() -> Path:
    # Resolved from app settings at call time (trust repair 2.6).
    return Path(settings.app_home) / "corrections.jsonl"


class FeedbackRequest(BaseModel):
    mandant_id: str
    question: str
    answer: str
    feedback: str  # "positive" | "negative"


@router.post("")
def submit_feedback(payload: FeedbackRequest):
    corrections_path = _corrections_path()
    corrections_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mandant_id": payload.mandant_id,
        "question": payload.question,
        "answer": payload.answer,
        "feedback": payload.feedback,
    }
    with open(corrections_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"status": "ok"}
