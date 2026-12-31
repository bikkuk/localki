"""Harness routes: one German question in, and one Mandant folder in.

Both intake routes are deliberately model-free. The announcement the user reads
is engine output; a model asked to describe a file it cannot verify is the
failure class this whole harness exists to prevent (spec §3, D6).
"""

from __future__ import annotations

import json
from typing import Iterator

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.api.routes.spreadsheet import _safe_project_id
from app.core.config import settings
from app.harness.audit import new_turn_id, record_tool_call
from app.harness.facts import FactStore
from app.harness.intake_scan import (
    eingang_dir,
    pending_files,
    scan_and_ingest,
    store_incoming,
)
from app.harness.loop import run_turn
from app.harness.registry import ToolContext, empty_state_lines

router = APIRouter(prefix="/harness", tags=["harness"])


class TurnRequest(BaseModel):
    question_de: str


class IntakeRequest(BaseModel):
    # Names the app itself has just written (a chat drop): complete by
    # construction, so the settle window does not apply to them.
    ready: list[str] = []


def _sse(event: dict) -> str:
    return f"event: {event['event']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


@router.get("/projects/{project_id}/empty-state")
def empty_state(project_id: str) -> dict:
    """The only place the user learns what the app can do — registry-derived."""
    return {
        "mandant": _safe_project_id(project_id),
        "lines": empty_state_lines(),
        "model": settings.ollama_chat_model,
    }


@router.post("/projects/{project_id}/turn")
def turn(project_id: str, payload: TurnRequest) -> StreamingResponse:
    project_id = _safe_project_id(project_id)
    question = str(payload.question_de or "").strip()
    if not question:
        raise HTTPException(status_code=422, detail="Bitte eine Frage eingeben.")

    def stream() -> Iterator[str]:
        store = FactStore()
        for event in run_turn(project_id, question, store):
            yield _sse(event)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/projects/{project_id}/intake/pending")
def intake_pending(project_id: str) -> dict:
    """The cheap peek: lists the folder, reads nothing, takes no lock."""
    project_id = _safe_project_id(project_id)
    names = pending_files(project_id)
    return {"count": len(names), "files": names, "folder": str(eingang_dir(project_id))}


@router.post("/projects/{project_id}/files")
async def receive_file(project_id: str, file: UploadFile = File(...)) -> dict:
    """A chat drop. Writes into this Mandant's Eingang and reads nothing —
    from here it is indistinguishable from a file the user filed herself."""
    project_id = _safe_project_id(project_id)
    try:
        content = await file.read()
    finally:
        await file.close()
    try:
        stored = store_incoming(project_id, file.filename or "", content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"file_name": stored}


@router.post("/projects/{project_id}/intake")
def intake(project_id: str, payload: IntakeRequest | None = None) -> StreamingResponse:
    project_id = _safe_project_id(project_id)
    ready = set(payload.ready) if payload else set()

    def stream() -> Iterator[str]:
        turn_id = new_turn_id()
        ctx = ToolContext(project_id=project_id, store=FactStore())
        for outcome in scan_and_ingest(project_id, ctx, ready=ready):
            record_tool_call(
                turn_id,
                project_id,
                "files.ingest",
                {"file_name": outcome.file_name, "kind": outcome.kind},
                "OK" if outcome.status != "REFUSED" else "REFUSED",
                outcome.status,
            )
            yield _sse({"event": "intake", "file_name": outcome.file_name,
                        "kind": outcome.kind, "status": outcome.status,
                        "text_de": outcome.text_de})
            yield _sse({"event": "trace", "tick": outcome.tick,
                        "tool": "files.ingest", "text_de": outcome.trace_de})
            for warning in outcome.warnings:
                yield _sse({"event": "warning", "text_de": warning})
        yield _sse({"event": "done", "turn_id": turn_id})

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _resolve_source(project_id: str, document_id: str):
    """Where the original is NOW.

    The path stored at ingest time points into the claim directory; the file
    is moved to Eingelesen/ immediately afterwards, and 5.6 will move it
    again. So the stored path is a hint, and the Mandant folder is the truth.
    """
    from pathlib import Path

    from app.harness.intake_scan import EINGELESEN, mandant_root
    from app.ocr import store

    stored = store.source_path(project_id, document_id)
    if stored and Path(stored).is_file():
        return Path(stored)
    for folder in (mandant_root(project_id) / EINGELESEN, mandant_root(project_id)):
        candidate = folder / Path(document_id).name
        if candidate.is_file():
            return candidate
    return None


@router.get("/projects/{project_id}/documents/{document_id}/crop")
def document_crop(project_id: str, document_id: str, page: int = 1, bbox: str = ""):
    """The pixels an ERKANNT figure was read from.

    A figure the user cannot check is not evidence. Rendered on demand from the
    file 5.2 moved into Eingelesen/, never stored twice; when the original is
    gone the panel falls back to page, box and confidence.
    """
    import io
    from pathlib import Path

    from fastapi.responses import Response

    from app.ocr import render, store

    project_id = _safe_project_id(project_id)
    source = _resolve_source(project_id, document_id)
    if source is None:
        raise HTTPException(status_code=404, detail="Original nicht mehr verfuegbar.")
    try:
        pages = render.render_pages(source)
        image = pages[max(0, page - 1)]
        values = [float(value) for value in bbox.split(",")] if bbox else []
        if len(values) == 4:
            pad = 12
            image = image.crop((
                max(0, values[0] - pad), max(0, values[1] - pad),
                min(image.width, values[2] + pad), min(image.height, values[3] + pad),
            ))
    except (IndexError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Ungueltiger Bildausschnitt.") from exc

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return Response(content=buffer.getvalue(), media_type="image/png")
