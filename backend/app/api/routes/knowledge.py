from __future__ import annotations
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from app.core.config import settings
from app.core.intake import classify, ingest_path
from app.core.services import get_knowledge_service, get_rag_agent

UTC = timezone.utc

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


class FolderIngestRequest(BaseModel):
    folder_path: str
    project_id: str
    client_id: str = ""
    fiscal_year: str = ""
    doc_category: str = ""
    notes: str = ""


class ChatRequest(BaseModel):
    query: str
    project_id: str
    top_k: int = 5
    stream: bool = False


class ProjectMeta(BaseModel):
    project_id: str
    name: str
    description: str = ""
    steuernummer: str = ""


# ── projects ──────────────────────────────────────────────────────────────────

@router.get("/projects")
def list_projects():
    svc = get_knowledge_service()
    return svc.list_projects()


@router.post("/projects")
def create_project(payload: ProjectMeta):
    svc = get_knowledge_service()
    return svc.create_project(
        project_id=payload.project_id,
        name=payload.name,
        description=payload.description,
        steuernummer=payload.steuernummer,
    )


@router.get("/projects/summary")
def projects_summary():
    svc = get_knowledge_service()
    projects = svc.list_projects()
    result = []
    for proj in projects:
        pid = proj["project_id"]
        docs = svc.list_documents(pid)
        error_count = len([d for d in docs if d.get("status") == "error"])
        result.append({**proj, "doc_count": len(docs), "error_count": error_count, "steuernummer": proj.get("steuernummer", "")})
    return result


@router.delete("/projects/{project_id}")
def delete_project(project_id: str):
    svc = get_knowledge_service()
    svc.delete_project(project_id)
    return {"status": "deleted", "project_id": project_id}


# ── ingest ──────────────────────────────────────────────────────────────────

@router.post("/projects/{project_id}/upload")
async def upload_file(
    project_id: str,
    file: UploadFile = File(...),
    client_id: str = Form(""),
    fiscal_year: str = Form(""),
    doc_category: str = Form(""),
    notes: str = Form(""),
):
    if not file.filename:
        raise HTTPException(400, "filename required")
    original_filename = file.filename
    suffix = Path(original_filename).suffix.lower()

    if classify(original_filename) == "unsupported":
        raise HTTPException(400, f"unsupported file type: {suffix}")

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(await file.read())
        tmp_path = Path(tmp.name)
    try:
        # Single upload channel, server-side classification (PROJECT.md Task
        # 1.5). The rule itself lives in app.core.intake since 5.2, so the
        # folder watcher and the harness folder scan obey the same one.
        outcome = ingest_path(project_id, tmp_path, original_filename, metadata={
            "client_id": client_id,
            "fiscal_year": fiscal_year,
            "doc_category": doc_category,
            "notes": notes,
        })
        if outcome.status == "REFUSED":
            raise HTTPException(400, {"error": outcome.text_de})
        if outcome.kind == "spreadsheet":
            payload = dict(outcome.detail.get("response") or {})
        else:
            payload = dict(outcome.detail.get("record") or {})
        payload["kind"] = outcome.kind
        payload["filename"] = original_filename
        return payload
    finally:
        tmp_path.unlink(missing_ok=True)


def _ingest_folder_files(project_id: str, folder: Path, folder_meta: dict) -> list[dict]:
    """Read every supported file in a folder through the shared rule."""
    results = []
    for file_path in sorted(folder.iterdir()):
        if not file_path.is_file() or classify(file_path.name) == "unsupported":
            continue
        outcome = ingest_path(project_id, file_path, file_path.name, metadata=folder_meta)
        results.append({
            "filename": outcome.file_name,
            "kind": outcome.kind,
            "status": "error" if outcome.status == "REFUSED" else "ok",
            "message": outcome.text_de,
        })
    return results


@router.post("/ingest-folder")
def ingest_folder(payload: FolderIngestRequest):
    folder = Path(payload.folder_path).expanduser().resolve()
    if not folder.exists() or not folder.is_dir():
        raise HTTPException(404, f"folder not found: {folder}")
    folder_meta = {
        "client_id": payload.client_id,
        "fiscal_year": payload.fiscal_year,
        "doc_category": payload.doc_category,
        "notes": payload.notes,
    }
    results = _ingest_folder_files(payload.project_id, folder, folder_meta)
    return {"ingested": len([r for r in results if r["status"] == "ok"]),
            "errors": len([r for r in results if r["status"] == "error"]),
            "results": results}


@router.post("/watch-folder")
def watch_folder(payload: FolderIngestRequest):
    folder = Path(payload.folder_path).expanduser().resolve()
    if not folder.exists() or not folder.is_dir():
        raise HTTPException(404, f"folder not found: {folder}")
    svc = get_knowledge_service()
    # First ingest everything that's there
    svc.ingest_folder(project_id=payload.project_id, folder_path=folder)
    # Then start watching
    svc.start_folder_watch(project_id=payload.project_id, folder_path=folder)
    return {"status": "watching", "folder": str(folder), "project_id": payload.project_id}


# ── list / delete ─────────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/documents")
def list_documents(project_id: str):
    svc = get_knowledge_service()
    return svc.list_documents(project_id)


@router.get("/projects/{project_id}/ingest-status")
def ingest_status(project_id: str):
    svc = get_knowledge_service()
    docs = svc.list_documents(project_id)
    return {
        "total": len(docs),
        "ok": len([d for d in docs if d.get("status") != "error"]),
        "errors": [d for d in docs if d.get("status") == "error"],
    }


@router.delete("/projects/{project_id}/documents/{document_id}")
def delete_document(project_id: str, document_id: str):
    svc = get_knowledge_service()
    if not svc.delete_document(project_id=project_id, document_id=document_id):
        raise HTTPException(404, "document not found")
    return {"status": "deleted", "document_id": document_id}


# ── chat / RAG ────────────────────────────────────────────────────────────────

@router.post("/chat")
def chat(payload: ChatRequest):
    agent = get_rag_agent()
    if payload.stream:
        def generate():
            for token in agent.stream_answer(
                project_id=payload.project_id,
                query=payload.query,
                top_k=payload.top_k,
            ):
                yield token
        return StreamingResponse(generate(), media_type="text/plain")
    return agent.answer(
        project_id=payload.project_id,
        query=payload.query,
        top_k=payload.top_k,
    )


# ── health ────────────────────────────────────────────────────────────────────

@router.get("/health")
def health():
    return {"status": "ok", "models": {
        "chat": settings.ollama_chat_model,
        "embedding": settings.ollama_embedding_model,
    }}


class ExportRequest(BaseModel):
    export_type: str = "answer"
    format: str = "pdf"
    title: str = "RAG Workstation Export"
    project_id: str
    content: list[dict]
    metadata: dict = {}


@router.post("/export")
def export_document(payload: ExportRequest):
    from core.ai_core.output.exporter import generate_export
    from fastapi.responses import Response
    file_bytes, filename, content_type = generate_export(payload)
    return Response(
        content=file_bytes,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── deviation detection ───────────────────────────────────────────────────────

class DeviationRequest(BaseModel):
    project_id: str
    document_id_a: str
    document_id_b: str
    label_a: str = "Vorjahr"
    label_b: str = "Aktuelles Jahr"
    stream: bool = True


@router.post("/detect-deviations")
def detect_deviations(payload: DeviationRequest):
    agent = get_rag_agent()
    if payload.stream:
        def generate():
            for token in agent.stream_deviation_report(
                project_id=payload.project_id,
                document_id_a=payload.document_id_a,
                document_id_b=payload.document_id_b,
                label_a=payload.label_a,
                label_b=payload.label_b,
            ):
                yield token
        return StreamingResponse(generate(), media_type="text/plain")
    return agent.deviation_report(
        project_id=payload.project_id,
        document_id_a=payload.document_id_a,
        document_id_b=payload.document_id_b,
        label_a=payload.label_a,
        label_b=payload.label_b,
    )


# ── watchlist ─────────────────────────────────────────────────────────────────

class WatchlistEntry(BaseModel):
    folder_path: str
    project_id: str
    label: str = ""


@router.get("/watchlist")
def get_watchlist():
    from core.ai_core.automation.watcher_service import load_watchlist
    return load_watchlist()


@router.post("/watchlist")
def add_to_watchlist(entry: WatchlistEntry):
    from core.ai_core.automation.watcher_service import load_watchlist, save_watchlist
    folder = Path(entry.folder_path).expanduser().resolve()
    if not folder.exists():
        raise HTTPException(404, f"Folder not found: {folder}")
    watchlist = load_watchlist()
    for w in watchlist:
        if w["folder_path"] == str(folder) and w["project_id"] == entry.project_id:
            return {"status": "already_watching"}
    watchlist.append({
        "folder_path": str(folder),
        "project_id": entry.project_id,
        "label": entry.label or folder.name,
        "added_at": datetime.now(UTC).isoformat(),
    })
    save_watchlist(watchlist)
    return {"status": "added", "folder": str(folder)}


@router.delete("/watchlist")
def remove_from_watchlist(folder_path: str, project_id: str):
    from core.ai_core.automation.watcher_service import load_watchlist, save_watchlist
    normalized = str(Path(folder_path).resolve())
    watchlist = load_watchlist()
    before = len(watchlist)
    watchlist = [
        w for w in watchlist
        if not (str(Path(w["folder_path"]).resolve()) == normalized and w["project_id"] == project_id)
    ]
    save_watchlist(watchlist)
    return {"status": "removed", "count": before - len(watchlist)}


# ── context card (P3-5) ───────────────────────────────────────────────────────

class ContextCardPayload(BaseModel):
    card: dict


@router.get("/projects/{project_id}/context-card")
def get_context_card_endpoint(project_id: str):
    from core.ai_core.memory.context_card import get_context_card
    svc = get_knowledge_service()
    return get_context_card(project_id, svc.data_dir)


@router.post("/projects/{project_id}/context-card")
def update_context_card_endpoint(project_id: str, payload: ContextCardPayload):
    from core.ai_core.memory.context_card import update_context_card
    svc = get_knowledge_service()
    try:
        return update_context_card(project_id, svc.data_dir, payload.card)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


# ── corrections (P3-4) ────────────────────────────────────────────────────────

@router.get("/projects/{project_id}/corrections")
def get_corrections(project_id: str):
    from core.ai_core.memory.learning_db import list_corrections
    return list_corrections(project_id)


# ── learning layer (5.5) ──────────────────────────────────────────────────────

class LearnConfirmPayload(BaseModel):
    scope: str = "buchung.konto"
    key_raw: str
    value: str
    source_ref: str = ""


@router.post("/projects/{project_id}/learn/confirm")
def confirm_learned_value(project_id: str, payload: LearnConfirmPayload):
    """The user accepted a value — the ONLY way a live observation is created.

    There is no endpoint that records what the assistant proposed on its own
    (spec 5.5 D5): confirmation is the event, not the proposal.
    """
    from app.learn.observations import LearnInputError, SourceKind, record

    try:
        row_id = record(
            project_id=project_id,
            scope=payload.scope,
            key_raw=payload.key_raw,
            value=payload.value,
            source_kind=SourceKind.BESTAETIGT,
            source_ref=payload.source_ref or "ui",
        )
    except LearnInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"id": row_id, "status": "gespeichert"}


@router.get("/projects/{project_id}/learn/lookup")
def lookup_learned_value(project_id: str, key_raw: str, scope: str = "buchung.konto"):
    """Read-only. Returns a Vorschlag with its count, never a verified figure."""
    from app.learn import patterns

    result = patterns.lookup(project_id, scope, key_raw)
    return {
        "outcome": result.outcome,
        "is_proposal": result.is_proposal,
        "key_norm": result.key_norm,
        "text_de": result.text_de,
        "value": result.pattern.value if result.pattern else "",
        "n": result.pattern.n if result.pattern else 0,
        "last_seen": result.pattern.last_seen if result.pattern else "",
        "competing": [{"value": v, "n": n} for v, n in result.competing],
    }


@router.get("/projects/{project_id}/learn/preferences")
def list_learned_preferences(project_id: str):
    from app.learn import store as learn_store

    return learn_store.read_preferences(project_id)


@router.post("/projects/{project_id}/learn/preferences/{preference_id}/deactivate")
def deactivate_learned_preference(project_id: str, preference_id: int):
    """Deactivate — never delete (spec 5.5 D10, §5.11 retention)."""
    from app.learn import store as learn_store

    if not learn_store.deactivate_preference(project_id, preference_id):
        raise HTTPException(status_code=404,
                            detail="Diese Regel ist nicht (mehr) aktiv.")
    return {"status": "deaktiviert"}


# ── audit log ─────────────────────────────────────────────────────────────────

@router.get("/audit-log")
def get_audit_log(project_id: str = "", limit: int = 50):
    import json as _json
    log_path = Path(settings.app_home) / "audit.jsonl"
    if not log_path.exists():
        return []
    entries: list[dict] = []
    try:
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = _json.loads(line)
                    if not project_id or entry.get("project_id") == project_id:
                        entries.append(entry)
                except Exception:
                    continue
    except Exception:
        return []
    return entries[-limit:]


# ── DATEV export (5.7a) ───────────────────────────────────────────────────────

class DatevProfilePayload(BaseModel):
    beraternummer: str
    mandantennummer: str
    wirtschaftsjahr_beginn: str          # JJJJMMTT
    sachkontenlaenge: int
    kontenrahmen: str                    # SKR03 | SKR04
    waehrung: str = "EUR"


@router.get("/projects/{project_id}/datev/profile")
def get_datev_profile(project_id: str):
    """Never 404s: "not filled in yet" is a normal state with a German hint."""
    from app.datev import profile as datev_profile

    try:
        loaded = datev_profile.load(project_id)
    except datev_profile.ProfileIncompleteError as exc:
        return {"vollstaendig": False, "hinweis_de": str(exc)}
    return {"vollstaendig": True, **loaded.__dict__}


@router.post("/projects/{project_id}/datev/profile")
def set_datev_profile(project_id: str, payload: DatevProfilePayload):
    from app.datev import profile as datev_profile

    try:
        datev_profile.save(project_id, **payload.model_dump())
    except datev_profile.ProfileIncompleteError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "gespeichert"}


class DatevExportPayload(BaseModel):
    belegart: str = "EINGANG"
    von: str                             # JJJJMMTT
    bis: str                             # JJJJMMTT
    # One Belegart applies to the whole batch, and S/H follows from it. Nothing
    # in the corpus says whether a Beleg is incoming or outgoing, so mixing the
    # two in one Mandant made an EINGANG export book the outgoing invoices as
    # debits. Omitted means "every ready Beleg", which is what it always did.
    document_ids: list[str] | None = None


@router.get("/projects/{project_id}/datev/belege")
def list_datev_belege(project_id: str, von: str, bis: str):
    """What the review screen shows BEFORE anything is exported.

    Deliberately answers without a profile: she fills the profile on this same
    screen, so requiring one would make the screen unreachable until it is
    already done. Every figure here is what OCR read, and every Vorschlag is a
    count over her own confirmed bookings — the model produces neither.
    """
    from app.datev.export_inputs import collect_belege
    from app.datev.proposal import PFLICHT_SCOPES
    from app.learn import patterns
    from app.ocr import store as ocr_store

    belege = []
    for beleg in collect_belege(project_id, von, bis):
        felder = ocr_store.read_fields(project_id, beleg.document_id)
        vorschlaege = {}
        for scope in PFLICHT_SCOPES:
            found = patterns.lookup(project_id, scope, beleg.lieferant)
            vorschlaege[scope] = {
                "outcome": found.outcome,
                "value": found.pattern.value if found.pattern else "",
                "n": found.pattern.n if found.pattern else 0,
                "text_de": found.text_de,
                "competing": [{"value": v, "n": n} for v, n in found.competing],
            }
        grund = _beleg_grund(project_id, beleg, von, bis, vorschlaege)
        belege.append({
            "document_id": beleg.document_id,
            "lieferant": beleg.lieferant,
            "brutto_text": next((f["value_text"] for f in felder
                                 if f["name"] == "brutto"), ""),
            "belegdatum": beleg.belegdatum,
            "rechnungsnummer": beleg.rechnungsnummer,
            "felder": felder,
            "vorschlaege": vorschlaege,
            "exportierbar": grund == "",
            "grund_de": grund,
        })
    return {"belege": belege, "von": von, "bis": bis}


def _beleg_grund(project_id: str, beleg, von: str, bis: str, vorschlaege: dict) -> str:
    """The same refusal the export would give, shown before she presses it.

    Runs the real ``propose`` against this one Beleg rather than reimplementing
    its rules — a second copy of them would drift and then lie to her.
    """
    from app.datev import profile as datev_profile
    from app.datev.buchung import Belegart
    from app.datev.proposal import propose, pruefe_zeitraum
    from app.learn import patterns

    try:
        loaded = datev_profile.load(project_id)
    except datev_profile.ProfileIncompleteError:
        # No profile yet: the period check still holds, and so do the lookups.
        try:
            ausserhalb = pruefe_zeitraum(beleg, von, bis)
        except ValueError as exc:
            return str(exc)
        if ausserhalb:
            return ausserhalb
        for found in vorschlaege.values():
            if found["outcome"] != patterns.EINDEUTIG:
                return found["text_de"]
        return ""
    try:
        result = propose(project_id, loaded, Belegart.EINGANG, [beleg], von, bis)
    except ValueError as exc:
        return str(exc)
    return result.ausschluesse[0].grund_de if result.ausschluesse else ""


def _selected_belege(belege: list, document_ids: list[str]) -> list:
    """Narrow the batch to what she ticked, and refuse anything it cannot honour.

    An id that is not in the batch is a refusal rather than a skip: a stale id
    from a screen loaded before the last ingest would otherwise shrink the
    export without saying so, and a booking that is simply missing is the
    hardest error for her to catch in DATEV afterwards.
    """
    if not document_ids:
        raise HTTPException(
            status_code=400,
            detail="Es wurde kein Beleg ausgewaehlt. Waehlen Sie mindestens "
                   "einen Beleg fuer den Stapel aus.",
        )
    vorhanden = {beleg.document_id for beleg in belege}
    fehlend = [doc_id for doc_id in document_ids if doc_id not in vorhanden]
    if fehlend:
        raise HTTPException(
            status_code=400,
            detail="Diese Belege sind nicht (mehr) vorhanden: "
                   + ", ".join(fehlend)
                   + ". Bitte laden Sie die Belegliste neu.",
        )
    gewaehlt = set(document_ids)
    return [beleg for beleg in belege if beleg.document_id in gewaehlt]


@router.post("/projects/{project_id}/datev/export")
def export_datev_stapel(project_id: str, payload: DatevExportPayload):
    """Builds a Buchungsstapel from recognised Belege and confirmed patterns.

    Nothing produced here is final: a Buchungsstapel imports as a batch the user
    reviews before Festschreibung, and that review is the approval gate this
    product claims (spec 5.7a D7).
    """
    from app.datev import export as datev_export
    from app.datev import profile as datev_profile
    from app.datev import validate as datev_validate
    from app.datev.export_inputs import collect_belege

    export_dir = Path(settings.app_home) / "Mandanten" / project_id / "Export"
    belege = collect_belege(project_id, payload.von, payload.bis)
    if payload.document_ids is not None:
        belege = _selected_belege(belege, payload.document_ids)
    try:
        result = datev_export.run(
            project_id, payload.belegart, payload.von, payload.bis,
            belege, export_dir,
        )
    except (datev_profile.ProfileIncompleteError,
            datev_validate.ExportRefused) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "datei": result.pfad.name if result.pfad else None,
        "zeilen": result.zeilen,
        "ausgeschlossen": result.ausgeschlossen,
        "bericht_de": result.bericht_de,
    }


@router.get("/projects/{project_id}/datev/exports")
def list_datev_exports(project_id: str):
    from app.datev import store as datev_store

    return datev_store.list_exports(project_id)
