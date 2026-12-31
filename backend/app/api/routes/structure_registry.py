"""
Structure Registry API routes — Blueprint §22.3 C-3, §22.6 G-2, §22.9 G-5, §24.2 Step 7.

POST /api/structure-registry/confirm
    Accepts the user's action after seeing the confirmation UI:
      "confirmed"      — save template (new or accept existing match) + map file hash
      "rejected"       — discard, no changes
      "force_redetect" — remove file hash from cache; frontend re-uploads with force_redetect=True

POST /api/structure-registry/report-bad-import
    Increments times_corrected on a template (G-2: 'Report bad import' action).
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from app.core.config import settings
from structure_registry import registry as _reg
from structure_registry.confirmation_flow import proposal_to_template
from structure_registry.models import StructureProposal

log = logging.getLogger(__name__)

router = APIRouter(prefix="/structure-registry", tags=["structure_registry"])


def _db_path() -> Path:
    # Resolved from app settings at call time (trust repair 2.6).
    return Path(settings.app_home) / "structure_registry.db"


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class ConfirmRequest(BaseModel):
    """
    Sent by the frontend after the user interacts with the confirmation UI.

    action:
      confirmed      — user approved the mapping (match or new)
      rejected       — user dismissed; do not save
      force_redetect — user clicked 'Force re-detect' (G-5); clear hash cache

    template_id:  Present when action='confirmed' and a match was found
                  (needs_confirmation flow). None for new_template saves.
    proposal:     Required when action='confirmed' and template_id is None
                  (saving a brand-new template from the confirmed proposal).
    match_score:  Forwarded from ConfirmationResult for stats logging.
    source_hint:  Optional label e.g. 'DATEV export' set by the user in the UI.
    """
    action: Literal["confirmed", "rejected", "force_redetect"]
    file_hash: str
    file_path: str
    template_id: Optional[str] = None
    proposal: Optional[StructureProposal] = None
    match_score: float = 0.0
    was_auto_matched: bool = False
    source_hint: Optional[str] = None


class ConfirmResponse(BaseModel):
    status: str               # "saved" | "rejected" | "force_redetect_required"
    template_id: Optional[str] = None
    action: str = ""


class ReportBadImportRequest(BaseModel):
    template_id: str


class ReportBadImportResponse(BaseModel):
    status: str
    template_id: str


# ---------------------------------------------------------------------------
# POST /confirm
# ---------------------------------------------------------------------------

@router.post("/confirm", response_model=ConfirmResponse)
def confirm_structure(payload: ConfirmRequest) -> ConfirmResponse:
    """
    Handle user action from the confirmation UI.

    confirmed + template_id  — existing match accepted:
        update stats, map file hash to template.
    confirmed + no template_id + proposal — new template:
        embed skeleton, save template, map file hash.
    rejected — nothing saved.
    force_redetect — remove file hash from file_template_map so the
        next upload runs full detection (G-5).
    """
    if payload.action == "rejected":
        return ConfirmResponse(status="rejected", action="rejected")

    if payload.action == "force_redetect":
        # G-5: wipe hash cache entry so next upload triggers full detection
        _reg.map_file_to_template(
            payload.file_hash,
            template_id="__force_redetect__",   # sentinel — matcher ignores this
            match_score=0.0,
            was_auto_matched=False,
            db_path=_db_path(),
        )
        return ConfirmResponse(status="force_redetect_required", action="force_redetect")

    # action == "confirmed"
    if payload.template_id:
        # Existing match confirmed by user (needs_confirmation flow)
        _reg.update_template_stats(
            payload.template_id,
            payload.match_score,
            was_auto_matched=False,
            db_path=_db_path(),
        )
        _reg.map_file_to_template(
            payload.file_hash,
            payload.template_id,
            payload.match_score,
            was_auto_matched=False,
            db_path=_db_path(),
        )
        return ConfirmResponse(
            status="saved",
            template_id=payload.template_id,
            action="confirmed",
        )

    # New template — proposal required
    if payload.proposal is None:
        raise HTTPException(
            status_code=422,
            detail="proposal is required when confirming a new template (template_id is absent)",
        )

    # Build template from confirmed proposal
    template = proposal_to_template(
        payload.proposal,
        confidence=payload.match_score,
        source_hint=payload.source_hint,
    )

    # Embed the LLM skeleton (blocking — runs in FastAPI thread pool)
    skeleton_text = payload.proposal.skeleton_text_llm.strip() or payload.proposal.skeleton_text_full.strip()
    if not skeleton_text:
        raise HTTPException(status_code=422, detail="proposal has no skeleton text — cannot embed")

    try:
        from core.ai_core.memory.embeddings import OllamaEmbeddingClient
        client = OllamaEmbeddingClient(
            base_url=settings.ollama_base_url,
            model=settings.ollama_embedding_model,
        )
        embedding = client.embed_query(skeleton_text)
    except Exception as exc:
        log.error("confirm_structure: embedding failed: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="Ollama embedding unavailable — cannot save template. Retry when Qwen is idle (G-4).",
        )

    saved_id = _reg.save_template(template, embedding, db_path=_db_path())
    _reg.map_file_to_template(
        payload.file_hash,
        saved_id,
        match_score=1.0,        # user explicitly confirmed — treat as perfect match
        was_auto_matched=False,
        db_path=_db_path(),
    )

    return ConfirmResponse(status="saved", template_id=saved_id, action="confirmed")


# ---------------------------------------------------------------------------
# POST /report-bad-import  (G-2)
# ---------------------------------------------------------------------------

@router.post("/report-bad-import", response_model=ReportBadImportResponse)
def report_bad_import(payload: ReportBadImportRequest) -> ReportBadImportResponse:
    """
    Increment times_corrected for a template.
    Called when the user clicks 'Report bad import' in the template management UI.
    Blueprint §22.6 G-2 — drift detection hook.
    Full drift-threshold enforcement (0.2 ratio) deferred to Phase 2.
    """
    _reg.increment_times_corrected(payload.template_id, db_path=_db_path())
    log.info("report_bad_import: times_corrected++ for template %s", payload.template_id)
    return ReportBadImportResponse(status="ok", template_id=payload.template_id)


# ---------------------------------------------------------------------------
# GET /templates  (read-only list for template management UI)
# ---------------------------------------------------------------------------

@router.get("/templates")
def list_templates() -> list[dict]:
    """Return summary of all saved templates (no embeddings)."""
    templates = _reg.list_templates(db_path=_db_path())
    return [
        {
            "id": t.id,
            "source_hint": t.source_hint,
            "confidence_on_creation": t.confidence_on_creation,
            "times_matched": t.times_matched,
            "times_corrected": t.times_corrected,
            "sheet_count": len(t.sheet_templates),
            "col_count": sum(len(st.column_mappings) for st in t.sheet_templates),
        }
        for t in templates
    ]


# ---------------------------------------------------------------------------
# POST /detect  — run full structure detection pipeline on an xlsx upload
# ---------------------------------------------------------------------------

@router.post("/detect")
async def detect_structure(
    file: UploadFile = File(...),
    project_id: str = Form(""),
) -> dict:
    """
    Run the structure detection pipeline (detect → skeleton → label → confirm_flow)
    on an uploaded Excel file. Returns action, score, proposal, and file_hash.

    Called by the frontend immediately after a successful .xlsx upload.
    The file is processed in a temp path and deleted after detection.
    The LLM labeling step (qwen2.5:14b) may take 20–60 s.
    """
    import hashlib
    import tempfile

    import openpyxl

    from structure_registry.detector import detect as _detect
    from structure_registry import skeleton as _sk
    from structure_registry.labeler import classify
    from structure_registry.matcher import StructureMatcher
    from structure_registry.confirmation_flow import run_confirmation_flow

    suffix = Path(file.filename).suffix.lower() if file.filename else ""
    if suffix not in (".xlsx", ".xls"):
        raise HTTPException(400, "only .xlsx / .xls files are supported for structure detection")

    content = await file.read()
    file_hash = hashlib.sha256(content).hexdigest()

    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)

    try:
        wb = openpyxl.load_workbook(str(tmp_path), data_only=True)
        proposal = _detect(wb, str(tmp_path), file_hash)

        skel = _sk.build(proposal)
        proposal = proposal.model_copy(update={
            "skeleton_text_full": skel.full_skeleton,
            "skeleton_text_llm": skel.llm_skeleton,
        })

        labeled = await classify(proposal)

        matcher = StructureMatcher()
        result = run_confirmation_flow(labeled, matcher, db_path=_db_path())
    except Exception as exc:
        log.error("detect_structure: pipeline failed: %s", exc)
        raise HTTPException(500, f"structure detection failed: {exc}")
    finally:
        tmp_path.unlink(missing_ok=True)

    return {
        "action": result.action,
        "match_score": result.match_score,
        "was_auto_matched": result.was_auto_matched,
        "template_id": result.template_id,
        "file_hash": file_hash,
        "sheet_count": len(labeled.sheets),
        "needs_review_count": len(result.needs_review_columns),
        "proposal": labeled.model_dump() if result.template_id is None else None,
    }
