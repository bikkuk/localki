"""Typed route surface for the Spreadsheet Evidence Engine (PROJECT.md 4.2).

Three routes wrap the engine facade: upload/ingest, per-sheet health, and
German numeric Q&A. The engine package never imports FastAPI; this module owns
the HTTP contract and maps the engine's answer dict onto it.

Status semantics (trust rule, PROJECT.md 1.1):
- VERIFIED   only when deterministic SQL over captured cells succeeded.
- AMBIGUOUS  when the engine asks a clarification question.
- UNVERIFIED when an answer was produced without cell-verified evidence
  (workbook-metadata answers, narrative RAG fallback). Not in the original
  three-state 4.2 contract; added so VERIFIED can keep meaning exactly
  "cell-verified" — see SESSION_CONTEXT deviation note.
- REFUSED    when the engine declined to answer (guards, missing schema).

Synchronous in Phase 1 (single user, bounded workloads); becomes a durable
job in Phase 4 (V3 12).
"""

from __future__ import annotations

import logging
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, Optional

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from app.core import answerability
from app.core.config import settings
from app.core.user_errors import user_safe
from core.query_rewriter import expand_query, expansion_terms
from engines.spreadsheet import SpreadsheetEngine, engine_config

logger = logging.getLogger("spreadsheet_routes")

router = APIRouter(prefix="/spreadsheet", tags=["spreadsheet"])

ALLOWED_SUFFIXES = {".xlsx", ".xls"}
_PROJECT_ID_RE = re.compile(r"^[a-z0-9-]+$")

# engine_config's storage overrides are process-global (engines/spreadsheet is
# single-DB by design, Phase 1). Serialising every ingest/health/query call
# through this lock is what makes per-Mandant DB pinning below race-free —
# two concurrent requests for two Mandanten must never interleave their
# override windows, or one could silently answer from the other's workbook.
_ENGINE_LOCK = threading.Lock()

# German-formatted number inside answer text, e.g. 44.840 / 44840,50 / -12,5
_GERMAN_NUMBER_RE = re.compile(r"-?\d{1,3}(?:\.\d{3})+(?:,\d+)?|-?\d+(?:,\d+)?")
_META_ROW_KEYS = {"rowid", "__source_rowid", "row_index", "column_index", "source_cell_ref", "source_cell_refs"}


# ── contract models ───────────────────────────────────────────────────────────


class SheetHealth(BaseModel):
    sheet_name: str
    ingest_status: Literal["COMPLETE", "INCOMPLETE"] = "COMPLETE"
    ingest_status_reason: str = ""
    # 2.4 formula completeness first-class: per-sheet formula capture state.
    # NOT_LOADED is also the safe default for ingests that predate 2.4.
    formula_status: Literal["COMPLETE", "PARTIAL", "NOT_LOADED"] = "NOT_LOADED"
    formula_status_reason: str = ""
    row_count_ingested: int = 0
    structural_block_count: int = 0
    confidence_min: Optional[float] = None
    confidence_max: Optional[float] = None
    flagged_fact_count: int = 0
    skipped: bool = False


class IngestResponse(BaseModel):
    workbook_id: str
    file_name: str
    sheets_processed: int = 0
    total_rows: int = 0
    total_chunks: int = 0
    errors: list[str] = []
    health_report: list[SheetHealth] = []
    completeness: Literal["OK", "WITH_ERRORS", "EMPTY"] = "OK"


class HealthResponse(BaseModel):
    workbook_id: str
    sheets: list[SheetHealth] = []
    warnings: list[str] = []


class QueryRequest(BaseModel):
    workbook_id: str
    question_de: str


class EvidenceItem(BaseModel):
    sheet: str = ""
    cell_ref: str = ""
    raw_value: Optional[str] = None


class QueryResponse(BaseModel):
    status: Literal["VERIFIED", "AMBIGUOUS", "UNVERIFIED", "REFUSED"]
    answer_de: str
    value: Optional[float] = None
    evidence: list[EvidenceItem] = []
    warnings: list[str] = []
    route_used: Optional[str] = None
    selected_sheet: Optional[str] = None
    sql: Optional[str] = None


# ── helpers ───────────────────────────────────────────────────────────────────


def _safe_project_id(project_id: str) -> str:
    pid = str(project_id or "").strip()
    if not pid or not _PROJECT_ID_RE.fullmatch(pid):
        raise HTTPException(status_code=422, detail="Ungültige Mandanten-ID.")
    return pid


def _project_root(project_id: str) -> Path:
    return Path(settings.data_dir) / "spreadsheet" / "projects" / _safe_project_id(project_id)


def _workbook_dir(project_id: str) -> Path:
    path = _project_root(project_id) / "workbooks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _project_engine_db_path(project_id: str) -> Path:
    # Deliberately NOT settings.central_db_path: Task 3.1 folded the engine's
    # tables into the single-tenant central localki.sqlite3, but that file has
    # no Mandant column and can only ever represent one workbook store. Per-
    # Mandant isolation needs one physical file per project_id; central_db.py
    # itself documents the engine's own tables as owned by its write paths,
    # not by the central migration runner, so this split is within bounds.
    path = _project_root(project_id)
    path.mkdir(parents=True, exist_ok=True)
    return path / "localki.sqlite3"


def _project_chroma_dir(project_id: str) -> Path:
    path = _project_root(project_id) / "chroma"
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _scoped_engine(project_id: str):
    """Pin the engine's global storage config to one Mandant for the duration
    of a single request, serialised by ``_ENGINE_LOCK`` (see module docstring
    note above) so no two Mandanten's requests can interleave."""
    db_path = _project_engine_db_path(project_id)
    chroma_dir = _project_chroma_dir(project_id)
    with _ENGINE_LOCK:
        engine_config.configure(engine_db_path=str(db_path), engine_chroma_dir=str(chroma_dir))
        try:
            yield SpreadsheetEngine(db_path=str(db_path))
        finally:
            engine_config.configure(engine_db_path=None, engine_chroma_dir=None)


def _safe_workbook_name(raw_filename: str) -> str:
    name = Path(str(raw_filename or "")).name.strip()
    if not name or Path(name).suffix.lower() not in ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=422,
            detail="Nur Excel-Arbeitsmappen (.xlsx/.xls) werden unterstützt.",
        )
    return name

def _sheet_health_items(report: list[dict]) -> list[SheetHealth]:
    items = []
    for entry in report:
        try:
            items.append(SheetHealth(**{k: v for k, v in entry.items() if k in SheetHealth.model_fields}))
        except Exception:  # defensive: report rows must never break the route
            logger.warning("Unlesbarer Health-Report-Eintrag: %r", entry)
    return items


def _parse_german_number(text: str) -> Optional[float]:
    match = _GERMAN_NUMBER_RE.search(str(text or ""))
    if not match:
        return None
    raw = match.group(0).replace(".", "").replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return None


def _first_numeric_in_row(row: dict) -> Optional[float]:
    for key, value in row.items():
        if str(key).lower() in _META_ROW_KEYS:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _extract_value(sql_result: dict | None, answer_de: str) -> Optional[float]:
    if sql_result:
        for row in sql_result.get("result_rows") or []:
            if isinstance(row, dict):
                value = _first_numeric_in_row(row)
                if value is not None:
                    return value
    return _parse_german_number(answer_de)


def _row_raw_value(row: dict) -> Optional[str]:
    value = _first_numeric_in_row(row)
    if value is not None:
        return str(int(value)) if float(value).is_integer() else str(value)
    for key, cell in row.items():
        if str(key).lower() not in _META_ROW_KEYS and isinstance(cell, str) and cell.strip():
            return cell
    return None


def _build_evidence(sql_result: dict | None, max_items: int = 20) -> list[EvidenceItem]:
    if not sql_result:
        return []
    selected_sheet = str(sql_result.get("selected_sheet") or "")
    evidence: list[EvidenceItem] = []
    for row in (sql_result.get("result_rows") or [])[:max_items]:
        if not isinstance(row, dict):
            continue
        sheet = str(row.get("sheet_name") or selected_sheet)
        raw_value = _row_raw_value(row)
        refs = row.get("source_cell_refs") or (
            [row["source_cell_ref"]] if row.get("source_cell_ref") else []
        )
        if refs:
            # A multi-ref row is an aggregate: its numeric value belongs to the
            # row, not to each contributing cell — claiming it per cell would
            # fabricate evidence.
            per_cell_value = raw_value if len(refs) == 1 else None
            for ref in refs[:max_items]:
                evidence.append(EvidenceItem(sheet=sheet, cell_ref=str(ref), raw_value=per_cell_value))
        elif sheet:
            evidence.append(EvidenceItem(sheet=sheet, cell_ref="", raw_value=raw_value))
        if len(evidence) >= max_items:
            break
    return evidence[:max_items]


def _map_answer(result: dict) -> QueryResponse:
    answer_de = str(result.get("answer") or "").strip()
    sql_result = result.get("sql_result") if isinstance(result.get("sql_result"), dict) else None
    sql_success = bool(sql_result and sql_result.get("success"))
    warnings: list[str] = []

    error_text = str(result.get("error") or "").strip()
    if error_text:
        # Engine internals stop here. The raw text (with its path) goes to the
        # log inside user_safe; the user gets a sentence she can act on.
        safe_text = user_safe(error_text, context="spreadsheet.query")
        if safe_text:
            warnings.append(safe_text)
    if result.get("fallback_used"):
        warnings.append("RAG-Fallback verwendet — Antwort ohne deterministische SQL-Prüfung.")
    if result.get("hybrid_mode"):
        warnings.append("Hybrid-Modus: SQL-Ergebnis mit narrativer Ergänzung.")
    for incomplete_sheet in (sql_result or {}).get("incomplete_sheets") or []:
        warnings.append(
            f"Blatt '{incomplete_sheet}' wurde wegen des Zeilenlimits nicht eingelesen "
            f"(INCOMPLETE) — Antworten berücksichtigen dieses Blatt nicht."
        )
    formula_status = str(result.get("formula_status") or "").strip()
    if formula_status and formula_status != "COMPLETE":
        formula_label = (
            "teilweise erfasst (PARTIAL)"
            if formula_status == "PARTIAL"
            else "nicht erfasst (NOT_LOADED)"
        )
        formula_sheet = str(result.get("formula_status_sheet") or "").strip()
        formula_reason = str(result.get("formula_status_reason") or "").strip()
        warnings.append(
            f"Formeln des Blatts '{formula_sheet}' {formula_label} — "
            f"formelabhängige Antworten können unvollständig sein. {formula_reason}".strip()
        )

    if result.get("clarification_needed"):
        status: str = "AMBIGUOUS"
        answer_de = answer_de or str(result.get("clarification_question") or "")
    elif sql_success:
        status = "VERIFIED"
    elif answer_de and not error_text:
        status = "UNVERIFIED"
        warnings.append("Antwort ohne zellgeprüfte Evidenz (Metadaten- oder narrativer Pfad).")
    else:
        status = "REFUSED"
        answer_de = answer_de or "Diese Frage kann nicht verlässlich beantwortet werden."

    return QueryResponse(
        status=status,  # type: ignore[arg-type]
        answer_de=answer_de,
        value=_extract_value(sql_result, answer_de) if status == "VERIFIED" else None,
        evidence=_build_evidence(sql_result) if sql_success else [],
        warnings=warnings,
        route_used=result.get("route_used"),
        selected_sheet=(sql_result or {}).get("selected_sheet"),
        sql=(sql_result or {}).get("sql_generated"),
    )


# ── routes ────────────────────────────────────────────────────────────────────


def ingest_workbook_for_project(project_id: str, raw_filename: str, content: bytes) -> IngestResponse:
    """Ingest a workbook into the Mandant-scoped engine store.

    Shared by the typed ``/spreadsheet`` upload route and the single-channel
    document upload (``/knowledge/.../upload``), which delegates here for any
    ``.xlsx``/``.xls`` file instead of rejecting it (PROJECT.md Task 1.5 still
    holds: this is the only place an xlsx gets ingested numerically).
    """
    project_id = _safe_project_id(project_id)
    workbook_name = _safe_workbook_name(raw_filename)
    target = _workbook_dir(project_id) / workbook_name
    target.write_bytes(content)

    with _scoped_engine(project_id) as engine:
        try:
            summary = engine.ingest(str(target))
        except Exception as exc:
            logger.exception("Ingestion fehlgeschlagen: %s", workbook_name)
            raise HTTPException(
                status_code=500,
                detail=f"Ingestion fehlgeschlagen: {user_safe(exc, context='spreadsheet.ingest')}",
            ) from exc
        errors = [str(item) for item in (summary.get("errors") or [])]
        health = _sheet_health_items(engine.health(workbook_name))

    sheets_processed = int(summary.get("sheets_processed") or 0)
    completeness: str = "OK"
    if errors:
        completeness = "WITH_ERRORS"
    if sheets_processed == 0:
        completeness = "EMPTY"

    return IngestResponse(
        workbook_id=workbook_name,
        file_name=str(summary.get("file_name") or workbook_name),
        sheets_processed=sheets_processed,
        total_rows=int(summary.get("total_rows") or 0),
        total_chunks=int(summary.get("total_chunks") or 0),
        errors=errors,
        health_report=health,
        completeness=completeness,  # type: ignore[arg-type]
    )


@router.post("/projects/{project_id}/workbooks", response_model=IngestResponse)
async def upload_workbook(project_id: str, file: UploadFile = File(...)) -> IngestResponse:
    """Ingest a workbook into the engine store (synchronous in Phase 1)."""
    try:
        content = await file.read()
    finally:
        await file.close()
    return ingest_workbook_for_project(project_id, file.filename or "", content)


@router.get("/projects/{project_id}/workbooks/{workbook_id}/health", response_model=HealthResponse)
def workbook_health(project_id: str, workbook_id: str) -> HealthResponse:
    """Per-sheet health for an ingested workbook."""
    workbook_name = _safe_workbook_name(workbook_id)
    with _scoped_engine(project_id) as engine:
        sheets = _sheet_health_items(engine.health(workbook_name))
    if not sheets:
        raise HTTPException(
            status_code=404,
            detail=f"Keine ingestierte Arbeitsmappe '{workbook_name}' gefunden.",
        )
    warnings = [
        f"Blatt '{item.sheet_name}' unvollständig eingelesen (Zeilenlimit): {item.ingest_status_reason}"
        for item in sheets
        if item.ingest_status == "INCOMPLETE"
    ]
    warnings += [
        f"Blatt '{item.sheet_name}' ohne strukturierte Blöcke übersprungen."
        for item in sheets
        if item.skipped and item.ingest_status != "INCOMPLETE"
    ]
    warnings += [
        (
            f"Blatt '{item.sheet_name}': Formeln "
            f"{'teilweise erfasst (PARTIAL)' if item.formula_status == 'PARTIAL' else 'nicht erfasst (NOT_LOADED)'}"
            f" — {item.formula_status_reason}"
        )
        for item in sheets
        if item.formula_status != "COMPLETE" and item.ingest_status != "INCOMPLETE"
    ]
    return HealthResponse(workbook_id=workbook_name, sheets=sheets, warnings=warnings)


@router.post("/projects/{project_id}/query", response_model=QueryResponse)
def query_workbook(project_id: str, payload: QueryRequest) -> QueryResponse:
    """German numeric/analytic Q&A against an ingested workbook."""
    workbook_name = _safe_workbook_name(payload.workbook_id)
    question = str(payload.question_de or "").strip()
    if not question:
        raise HTTPException(status_code=422, detail="Bitte eine Frage angeben (question_de).")

    with _scoped_engine(project_id) as engine:
        try:
            result = engine.query(question, workbook_name)
        except Exception as exc:
            logger.exception("Engine-Abfrage fehlgeschlagen: %s", workbook_name)
            raise HTTPException(
                status_code=500,
                detail=f"Abfrage fehlgeschlagen: {user_safe(exc, context='spreadsheet.query')}",
            ) from exc

    if not isinstance(result, dict):
        raise HTTPException(status_code=500, detail="Unerwartetes Engine-Ergebnis.")
    return _withhold_if_unanswerable(project_id, workbook_name, question,
                                     _map_answer(result))


def _synonyms_for(term: str) -> list[str]:
    """The other spellings of ONE term, from the F03 synonym map."""
    return [word for word in expand_query(term).split() if word.casefold() != term.casefold()]


def _is_domain_term(word: str) -> bool:
    """A lowercase word the F03 map knows ("prepayments") is a subject even in
    a German sentence, where only capitalised words otherwise count."""
    return bool(expansion_terms(word))


def _withhold_if_unanswerable(
    project_id: str, workbook_name: str, question: str, response: QueryResponse,
) -> QueryResponse:
    """VERIFIZIERT may not outlive the subject of the question.

    ``_map_answer`` grants VERIFIED whenever the generated SQL returned rows,
    which is a statement about arithmetic, not about relevance. A question
    about something the workbook never mentions falls through to a generic
    totals query — that query returns rows, so the badge was granted. Measured
    2026-08-04: „Wie hoch ist der Bitcoin-Bestand?" returned 1.334,99 EUR from
    the same cells as a legitimate question about Bruttobetraege.

    The check runs only on VERIFIED and only ever downgrades, so nothing that
    was already a refusal can be made to look better by it.
    """
    if response.status != "VERIFIED":
        return response

    try:
        verdict = answerability.check(
            str(_project_engine_db_path(project_id)), workbook_name, question,
            synonym_fn=_synonyms_for,
            known_term_fn=_is_domain_term,
        )
    except Exception:  # a relevance check must never cost a correct answer
        logger.exception("Antwortbarkeit nicht pruefbar: %s", workbook_name)
        return response

    if not verdict.provable_absence:
        return response

    logger.info("Antwort zurueckgehalten (%s): %s fehlt in %s",
                question[:80], ",".join(verdict.missing), workbook_name)
    return QueryResponse(
        status="REFUSED",
        answer_de=answerability.refusal_de(verdict, workbook_name),
        value=None,
        evidence=[],
        warnings=[*response.warnings,
                  "Begriffe ohne Entsprechung in der Arbeitsmappe: "
                  + ", ".join(verdict.missing)],
        route_used=response.route_used,
        selected_sheet=response.selected_sheet,
        sql=response.sql,
    )
