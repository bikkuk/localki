from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.db.session_store import (
    new_session,
    save_session,
    load_session,
    load_last_session,
    list_sessions,
    delete_session,
)

router = APIRouter(prefix="/sessions", tags=["sessions"])


class SaveRequest(BaseModel):
    session_id: str
    mandant_id: str
    messages: list


class NewSessionRequest(BaseModel):
    mandant_id: str


@router.post("/new")
def api_new_session(body: NewSessionRequest):
    try:
        session_id = new_session(body.mandant_id)
        return {"session_id": session_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/save")
def api_save_session(body: SaveRequest):
    try:
        save_session(body.session_id, body.mandant_id, body.messages)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/list/{mandant_id}")
def api_list_sessions(mandant_id: str):
    try:
        sessions = list_sessions(mandant_id)
        return {"sessions": sessions}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/load/{session_id}")
def api_load_session(session_id: str):
    try:
        session = load_session(session_id)
        messages = session["messages"] if session else []
        return {"messages": messages}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/load_last/{mandant_id}")
def api_load_last_session(mandant_id: str):
    try:
        session = load_last_session(mandant_id)
        if session is None:
            return {"session_id": None, "messages": []}
        return {"session_id": session["id"], "messages": session["messages"]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/clear/{session_id}")
def api_clear_session(session_id: str):
    try:
        delete_session(session_id)
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
