"""The single place that decides what an arriving file IS (PROJECT.md 3.1.5).

Before 5.2 this decision was eleven lines inside ``knowledge.upload_file``.
Every other intake path therefore either re-implemented it or skipped it —
and the folder watcher skipped it, so a workbook landing in a watched folder
was silently discarded (spec §1b).

This module adds NO ingestion path. It chooses between the two that already
exist and are already tested, and it never raises: a caller iterating a
folder must not be stopped by one bad file.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.core.archive import ArchiveError, archive_source
from app.core.user_errors import user_safe

logger = logging.getLogger(__name__)

SPREADSHEET_SUFFIXES = {".xlsx", ".xls"}

IntakeKind = Literal["spreadsheet", "document", "unsupported"]
IntakeStatus = Literal["OK", "WITH_ERRORS", "SKIPPED", "REFUSED"]


@dataclass
class IntakeOutcome:
    kind: IntakeKind
    file_name: str
    status: IntakeStatus
    text_de: str          # the announcement line the user reads
    trace_de: str         # the quiet one-liner under it
    tick: Literal["ok", "warn"] = "ok"
    warnings: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)   # for callers and the audit row


def classify(file_name: str) -> IntakeKind:
    """Workbook, document, or neither. The one authority for Task 1.5."""
    from core.ai_core.memory.document_loader import SUPPORTED_SUFFIXES

    suffix = Path(str(file_name or "")).suffix.lower()
    if suffix in SPREADSHEET_SUFFIXES:
        return "spreadsheet"
    if suffix in SUPPORTED_SUFFIXES:
        return "document"
    return "unsupported"


def ingest_path(
    project_id: str,
    path: Path,
    original_filename: str = "",
    metadata: dict | None = None,
) -> IntakeOutcome:
    """Read one file into the right store for one Mandant. Never raises.

    ``metadata`` (client_id / fiscal_year / doc_category / notes) applies to
    documents only — the Spreadsheet Engine has no such concept. The old
    upload screen collects these, renders two of them in its document list,
    and gates a confirmation dialog on doc_category, so they are load-bearing.
    """
    path = Path(path)
    name = original_filename or path.name
    kind = classify(name)

    if kind == "unsupported":
        return IntakeOutcome(
            kind="unsupported",
            file_name=name,
            status="REFUSED",
            text_de=f"„{name}“ wurde nicht eingelesen — dieses Dateiformat wird nicht unterstützt.",
            trace_de=f"{name}: Format nicht unterstützt",
            tick="warn",
            warnings=[f"„{name}“ liegt weiterhin unverändert vor."],
        )

    # 5.11a: the copy is made BEFORE the read, and a file that cannot be copied
    # is not read at all. Both halves matter — 35 of 91 indexed documents are
    # already gone from disk because this app ingested files it never kept.
    try:
        gesichert = archive_source(project_id, path, name)
    except ArchiveError as exc:
        logger.error("Nicht archiviert, daher nicht eingelesen (%s): %s", name, exc)
        return IntakeOutcome(
            kind=kind,
            file_name=name,
            status="REFUSED",
            text_de=str(exc),
            trace_de=f"{name}: nicht gesichert, nicht eingelesen",
            tick="warn",
            warnings=[f"„{name}“ liegt weiterhin unverändert vor."],
        )

    try:
        if kind == "spreadsheet":
            outcome = _ingest_workbook(project_id, path, name)
        else:
            outcome = _ingest_document(project_id, path, name, metadata or {})
        outcome.detail.setdefault("sha256", gesichert.sha256)
        outcome.detail.setdefault("vault_relpath", gesichert.vault_relpath)
        return outcome
    except Exception as exc:  # one bad file must never end a folder scan
        logger.exception("Einlesen fehlgeschlagen (%s, Mandant %s)", name, project_id)
        reason = user_safe(exc, context=f"intake/{project_id}")
        return IntakeOutcome(
            kind=kind,
            file_name=name,
            status="REFUSED",
            text_de=f"„{name}“ konnte nicht eingelesen werden. {reason}".strip(),
            trace_de=f"{name}: nicht eingelesen",
            tick="warn",
            warnings=[reason] if reason else [],
        )


def _ingest_workbook(project_id: str, path: Path, name: str) -> IntakeOutcome:
    from app.api.routes import spreadsheet as spreadsheet_routes

    response = spreadsheet_routes.ingest_workbook_for_project(
        project_id, name, path.read_bytes()
    )
    incomplete = [
        sheet.sheet_name
        for sheet in response.health_report
        if sheet.ingest_status != "COMPLETE"
    ]
    warnings = [f"Blatt '{sheet}' unvollständig eingelesen." for sheet in incomplete]
    warnings += [user_safe(item, context="intake/workbook") for item in response.errors]
    warnings = [w for w in warnings if w]

    return IntakeOutcome(
        kind="spreadsheet",
        file_name=response.file_name,
        status="WITH_ERRORS" if warnings else "OK",
        text_de=(f"{response.file_name} eingelesen: {response.sheets_processed} Blatt/Blätter, "
                 f"{response.total_rows} Zeilen."),
        trace_de=(f"{response.file_name} eingelesen — {response.sheets_processed} Blatt/Blätter"
                  + (f", {len(incomplete)} unvollständig" if incomplete else ", vollständig")),
        tick="warn" if warnings else "ok",
        warnings=warnings,
        detail={"response": response.model_dump(),
                "sheets": response.sheets_processed,
                "rows": response.total_rows,
                "chunks": response.total_chunks,
                "completeness": response.completeness},
    )


def _persist_ocr(project_id: str, name: str, path: Path) -> int:
    """Keep an OCR'd Beleg's boxes and fields (5.3). Never breaks an ingest.

    The text already reached the index through the loader; this is the
    provenance an ERKANNT figure cites. A failure here costs the evidence
    panel a crop, which must not cost the user the document.
    """
    from core.ai_core.memory.document_loader import take_last_ocr_pages

    pages = take_last_ocr_pages()
    if not pages:
        return 0
    try:
        from app.ocr import fields as ocr_fields
        from app.ocr import store as ocr_store

        found = ocr_fields.extract(pages)
        ocr_store.save_document(project_id, name, str(path), pages, found)
        return len(found)
    except Exception:
        logger.exception("OCR-Nachweise konnten nicht gespeichert werden (%s)", name)
        return 0


def _persist_audio(project_id: str, name: str, path: Path) -> dict:
    """Keep a recording's segments and minute items (5.4). Never breaks an ingest.

    The transcript already reached the index through the loader; this is the
    timestamp an extracted decision cites. Note there is no figure here and
    no fact registration anywhere below it — spec 5.4 D3.
    """
    from core.ai_core.memory.document_loader import take_last_audio_transcript

    transcript = take_last_audio_transcript()
    if transcript is None:
        return {}
    try:
        from app.audio import minutes as audio_minutes
        from app.audio import store as audio_store

        items = audio_minutes.extract(transcript.segments)
        audio_store.save_document(project_id, name, str(path), transcript, items)
        return {
            "segments": len(transcript.segments),
            "items": len(items),
            "language": transcript.language,
            "duration_s": transcript.duration,
        }
    except Exception:
        logger.exception("Transkript konnte nicht gespeichert werden (%s)", name)
        return {}


def _audio_announcement(audio: dict) -> tuple[str, str]:
    """The two German lines an ingested recording adds. Empty when not audio."""
    if not audio:
        return "", ""
    minutes = int(audio.get("duration_s") or 0) // 60
    seconds = int(audio.get("duration_s") or 0) % 60
    spoken = f" ({minutes}:{seconds:02d} Aufnahme)"
    language = str(audio.get("language") or "")
    heard = "" if language.lower().startswith("de") else f", gesprochene Sprache: {language}"
    items = int(audio.get("items") or 0)
    found = f", {items} Notiz(en) mit Zeitmarke" if items else ", keine Beschlüsse erkannt"
    return spoken + heard, f", {audio.get('segments', 0)} Sprachabschnitt(e){found}"


def _ingest_document(project_id: str, path: Path, name: str, metadata: dict) -> IntakeOutcome:
    from app.core import services

    record = services.get_knowledge_service().ingest_file(
        project_id=project_id, file_path=path, original_filename=name, metadata=metadata
    )
    recognised = _persist_ocr(project_id, name, path)
    audio = _persist_audio(project_id, name, path)

    if record.get("status") == "skipped":
        return IntakeOutcome(
            kind="document",
            file_name=name,
            status="SKIPPED",
            text_de=f"„{name}“ war bereits eingelesen — unverändert übernommen.",
            trace_de=f"{name}: bereits vorhanden, übersprungen",
            detail={"record": record},
        )

    chunks = int(record.get("chunk_count") or 0)
    scanned = " (per Texterkennung gelesen)" if recognised else ""
    heard, heard_trace = _audio_announcement(audio)
    return IntakeOutcome(
        kind="document",
        file_name=name,
        status="OK",
        text_de=f"{name} eingelesen: {chunks} Textabschnitt(e){scanned}{heard}.",
        trace_de=f"{name} eingelesen — {chunks} Abschnitt(e)"
                 + (f", {recognised} Belegwert(e) erkannt" if recognised else "")
                 + heard_trace,
        detail={"record": record, "chunks": chunks, "beleg_fields": recognised,
                **({"audio": audio} if audio else {})},
    )
