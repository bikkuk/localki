"""
analyst_agent.py

Human-like workbook orchestration layer for LocalKI.
It sits above the current stable SQL/RAG/formula modules.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

from .answerer import ask as legacy_ask
from .engine_config import get_num_ctx, get_ollama_url, get_reasoning_model
from app.core.ollama_guard import assert_prompt_fit, think_field
from .memo_engine import load_all_memos
from .classifier import classify_query
from .runtime_observability import log_runtime_event
from .query import (
    get_file_index_summary,
    get_question_numeric_entities,
    get_sheet_entity_summary,
    format_german_number,
    get_db_connection,
    get_sample_rows,
    load_schema_fingerprint,
    query_excel_data,
    rank_sheet_candidates,
    resolve_table_name,
)

REASONING_TIMEOUT = 90
DEEP_REASON_TIMEOUT = 180
MAX_REASONING_CONTEXT_CHARS = 4000

logger = logging.getLogger("analyst_agent")

SQL_LIKE_ROUTES = {
    "SQL_LOOKUP",
    "SQL_AGGREGATION",
    "EXPLAIN_FIGURE",
    "DISCREPANCY",
    "PERIOD_COMPARISON",
}

DEEP_REASON_ROUTES = {"DISCREPANCY", "PERIOD_COMPARISON", "EXPLAIN_FIGURE"}


@dataclass(init=False)
class AmbiguityResponse:
    """Structured response for low-confidence numeric answers."""

    value_found: object | None
    source_cell: str | None
    confidence: float | None
    reason: str
    action: str
    flag_reason: str | None = None

    def __init__(
        self,
        *,
        value_found: object | None = None,
        source_cell: str | None = None,
        confidence: float | None,
        reason: str | None = None,
        action: str | None = None,
        flag_reason: str | None = None,
        source_cell_ref: str | None = None,
    ) -> None:
        self.value_found = value_found
        self.source_cell = source_cell if source_cell is not None else source_cell_ref
        self.confidence = confidence
        self.reason = reason or "Unsichere Zuordnung"
        self.action = action or "Bitte im Workbook pr\u00fcfen"
        self.flag_reason = flag_reason

    @property
    def message(self) -> str:
        return f"{self.reason} \u2013 {self.action}"

    @property
    def source_cell_ref(self) -> str | None:
        return self.source_cell

    @property
    def source_cell_refs(self) -> list[str]:
        if not self.source_cell:
            return []
        return [part.strip() for part in str(self.source_cell).split(",") if part.strip()]

    def to_dict(self) -> dict:
        return {
            "message": self.message,
            "value_found": self.value_found,
            "source_cell": self.source_cell,
            "confidence": self.confidence,
            "reason": self.reason,
            "action": self.action,
            "value": self.value_found,
            "source_cell_refs": self.source_cell_refs,
            "flag_reason": self.flag_reason,
        }


def _normalize_text(text: str) -> str:
    """Normalize German text into an ASCII-friendly lowercase form."""
    normalized = str(text).casefold()
    replacements = {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "ß": "ss",
    }
    for source, target in replacements.items():
        normalized = normalized.replace(source, target)
    return normalized


def _coerce_number(value: object) -> float | None:
    """Convert workbook values to float when they look numeric."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
        try:
            return float(text)
        except ValueError:
            return None
    if re.fullmatch(r"[-+]?\d[\d,]*\.\d+", text):
        try:
            return float(text.replace(",", ""))
        except ValueError:
            return None
    if re.fullmatch(r"[-+]?\d[\d.]*,\d+", text):
        try:
            return float(text.replace(".", "").replace(",", "."))
        except ValueError:
            return None
    return None


def _extract_result_value(rows: list[dict]) -> object | None:
    """Extract a representative value from SQL result rows for ambiguity payloads."""
    preferred_keys = (
        "value_numeric",
        "value",
        "sum_value",
        "total_value",
        "result_value",
        "value_text",
    )
    for row in rows:
        for key in preferred_keys:
            value = row.get(key)
            if value not in (None, ""):
                return value
        for key, value in row.items():
            if key.startswith("_") or value in (None, ""):
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value
            if isinstance(value, str) and _coerce_number(value) is not None:
                return value
    return None


def _load_source_facts_for_gate(
    file_reference: str,
    sql_result: dict,
) -> list[dict]:
    """Load source fact metadata used by the numeric SQL answer."""
    rows = sql_result.get("result_rows") or []
    if not rows:
        return []

    fact_keys = {
        (
            str(row.get("sheet_name", "") or "").strip(),
            str(row.get("source_cell_ref", "") or "").strip(),
        )
        for row in rows
        if str(row.get("source_cell_ref", "") or "").strip()
    }

    fallback_facts = []
    for row in rows:
        source_cell_ref = str(row.get("source_cell_ref", "") or "").strip()
        if not source_cell_ref:
            continue
        confidence = row.get("confidence")
        try:
            confidence = float(confidence) if confidence not in (None, "") else None
        except (TypeError, ValueError):
            confidence = None
        fallback_facts.append(
            {
                "sheet_name": str(row.get("sheet_name", "") or "").strip(),
                "source_cell_ref": source_cell_ref,
                "confidence": confidence,
                "flagged": int(bool(row.get("flagged"))),
                "flag_reason": str(row.get("flag_reason", "") or "").strip() or None,
            }
        )

    if not fact_keys:
        return fallback_facts

    try:
        conn = get_db_connection()
    except Exception as exc:
        logger.warning("Confidence-Gate konnte DB-Verbindung nicht oeffnen: %s", exc)
        return fallback_facts
    if conn is None or not hasattr(conn, "execute"):
        return fallback_facts

    try:
        file_summary = get_file_index_summary(conn, file_reference) or {}
        file_path = str(file_summary.get("file_path", "") or "").strip()
        file_name = str(file_summary.get("file_name", "") or Path(file_reference).name).strip()
        file_filters = []
        params: list[object] = []
        if file_path:
            file_filters.append("file_path = ?")
            params.append(file_path)
        if file_name:
            file_filters.append("file_name = ?")
            params.append(file_name)
        if not file_filters:
            return fallback_facts

        source_cell_refs = sorted({source_cell_ref for _, source_cell_ref in fact_keys})
        placeholders = ", ".join("?" for _ in source_cell_refs)
        query = (
            "SELECT sheet_name, source_cell_ref, confidence, flagged, flag_reason "
            "FROM workbook_canonical_facts "
            f"WHERE ({' OR '.join(file_filters)}) "
            f"AND source_cell_ref IN ({placeholders})"
        )
        params.extend(source_cell_refs)
        cursor = conn.execute(query, params)
        rows = cursor.fetchall()
        if not isinstance(rows, (list, tuple)):
            return fallback_facts
    except Exception as exc:
        logger.warning("Confidence-Gate konnte Fakten nicht laden: %s", exc)
        return fallback_facts
    finally:
        try:
            conn.close()
        except Exception:
            pass

    facts_by_key = {
        (str(sheet_name or "").strip(), str(source_cell_ref or "").strip()): {
            "sheet_name": str(sheet_name or "").strip(),
            "source_cell_ref": str(source_cell_ref or "").strip(),
            "confidence": float(confidence) if confidence not in (None, "") else None,
            "flagged": int(flagged or 0),
            "flag_reason": str(flag_reason or "").strip() or None,
        }
        for sheet_name, source_cell_ref, confidence, flagged, flag_reason in rows
    }

    resolved_facts = []
    for fallback_fact in fallback_facts:
        key = (fallback_fact["sheet_name"], fallback_fact["source_cell_ref"])
        resolved_facts.append(facts_by_key.get(key, fallback_fact))
    return resolved_facts


def _build_ambiguity_response(file_reference: str, sql_result: dict) -> AmbiguityResponse | None:
    """Return an ambiguity response when numeric source facts fail the confidence gate."""
    source_facts = _load_source_facts_for_gate(file_reference, sql_result)
    if not source_facts:
        return None

    failing_facts = [
        fact
        for fact in source_facts
        if (
            fact.get("flagged") == 1
            or (
                fact.get("confidence") is not None
                and float(fact.get("confidence") or 0.0) < 0.55
            )
        )
    ]
    if not failing_facts:
        return None

    confidence_values = [
        float(fact.get("confidence"))
        for fact in failing_facts
        if fact.get("confidence") is not None
    ]
    source_cell_refs = sorted(
        {
            str(fact.get("source_cell_ref", "") or "").strip()
            for fact in failing_facts
            if str(fact.get("source_cell_ref", "") or "").strip()
        }
    )
    flag_reason = next(
        (
            str(fact.get("flag_reason", "") or "").strip()
            for fact in failing_facts
            if str(fact.get("flag_reason", "") or "").strip()
        ),
        None,
    )
    reason = (
        "Markierter Fakt"
        if any(int(fact.get("flagged") or 0) == 1 for fact in failing_facts)
        else "Unsichere Zuordnung"
    )
    return AmbiguityResponse(
        value_found=_extract_result_value(sql_result.get("result_rows") or []),
        source_cell=", ".join(source_cell_refs) if source_cell_refs else None,
        confidence=min(confidence_values) if confidence_values else None,
        reason=reason,
        flag_reason=flag_reason,
    )


def _attach_sql_result_provenance(result: dict, file_reference: str, sql_result: dict | None) -> None:
    """Promote fact-level SQL provenance to the top-level analyst result payload."""
    if not sql_result:
        return

    rows = sql_result.get("result_rows") or []
    source_sheets: list[str] = []
    source_cell_refs: list[str] = []
    confidence_values: list[float] = []

    for row in rows:
        sheet_name = str(row.get("sheet_name", "") or "").strip()
        if sheet_name and sheet_name not in source_sheets:
            source_sheets.append(sheet_name)

        source_cell_ref = str(row.get("source_cell_ref", "") or "").strip()
        if source_cell_ref and source_cell_ref not in source_cell_refs:
            source_cell_refs.append(source_cell_ref)

        try:
            confidence = row.get("confidence")
            if confidence not in (None, ""):
                confidence_values.append(float(confidence))
        except (TypeError, ValueError):
            pass

    if not source_sheets:
        selected_sheet = str(sql_result.get("selected_sheet", "") or "").strip()
        if selected_sheet:
            source_sheets.append(selected_sheet)

    result["source_workbook"] = str(file_reference or "").strip() or Path(file_reference).name
    result["source_sheets"] = source_sheets
    result["source_cell_refs"] = source_cell_refs
    result["confidence"] = min(confidence_values) if confidence_values else None
    result["warning_state"] = bool(result.get("fallback_used") or result.get("ambiguity_response"))


def _finalize_legacy_result(
    legacy_result: dict,
    *,
    file_reference: str,
    route_prefix: str | None = None,
    fallback_used: bool | None = None,
    analyst_plan: str | None = None,
    sheets_consulted: list[str] | None = None,
    default_source_sheets: list[str] | None = None,
    force_warning_state: bool | None = None,
) -> dict:
    """Normalize legacy fallback payloads to the analyst provenance and ambiguity contract."""
    if route_prefix is not None:
        legacy_result["route_used"] = f"{route_prefix} -> {legacy_result.get('route_used', 'Legacy')}"
    if fallback_used is not None:
        legacy_result["fallback_used"] = fallback_used
    if analyst_plan is not None:
        legacy_result.setdefault("analyst_plan", analyst_plan)
    if sheets_consulted is not None:
        legacy_result.setdefault("sheets_consulted", list(sheets_consulted))
    else:
        legacy_result.setdefault("sheets_consulted", [])

    sql_result = legacy_result.get("sql_result")
    if isinstance(sql_result, dict) and sql_result.get("success") and sql_result.get("result_count", 0) > 0:
        _attach_sql_result_provenance(legacy_result, file_reference, sql_result)
        ambiguity_response = _build_ambiguity_response(file_reference, sql_result)
        if ambiguity_response is not None:
            legacy_result["answer"] = ambiguity_response.message
            legacy_result["ambiguity_response"] = ambiguity_response.to_dict()

    legacy_result["source_workbook"] = str(file_reference or "").strip() or Path(file_reference).name
    legacy_result["source_sheets"] = list(
        legacy_result.get("source_sheets")
        or legacy_result.get("sheets_consulted")
        or default_source_sheets
        or []
    )
    if legacy_result.get("source_cell_refs"):
        legacy_result["source_cell_refs"] = list(legacy_result.get("source_cell_refs") or [])
    elif legacy_result.get("source_cell"):
        legacy_result["source_cell_refs"] = [str(legacy_result.get("source_cell"))]
    else:
        legacy_result["source_cell_refs"] = []
    legacy_result.setdefault("confidence", None)

    computed_warning_state = bool(legacy_result.get("fallback_used") or legacy_result.get("ambiguity_response"))
    if force_warning_state is None:
        legacy_result["warning_state"] = computed_warning_state
    else:
        legacy_result["warning_state"] = bool(force_warning_state or computed_warning_state)
    return legacy_result


def _ollama_generate(
    prompt: str,
    system: str,
    timeout: int = REASONING_TIMEOUT,
    num_predict: int = 900,
) -> str:
    """Call the configured local reasoning model."""
    log_runtime_event(
        "analyst_agent",
        "reason_over_context",
        "ollama_local",
        {
            "model": get_reasoning_model(),
            "timeout": timeout,
            "num_predict": num_predict,
        },
    )
    num_ctx = get_num_ctx()
    response = requests.post(
        f"{get_ollama_url()}/api/generate",
        json={
            "model": get_reasoning_model(),
            "system": system,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": 0.1,
                "num_predict": num_predict,
                "num_ctx": num_ctx,
            },
            **think_field(),
        },
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    assert_prompt_fit(payload, num_ctx, "analyst.reason_over_context")
    return payload.get("response", "").strip()


def _guess_sheet_type(sheet_name: str) -> str:
    """Infer a coarse sheet type from the sheet name."""
    normalized = sheet_name.casefold()
    if any(token in normalized for token in ("summary", "title", "contents")):
        return "summary"
    if any(token in normalized for token in ("journal",)):
        return "journal"
    if any(token in normalized for token in ("review", "questionnaire", "chklst")):
        return "checklist"
    if any(token in normalized for token in ("issues", "diagnostic")):
        return "diagnostic"
    if any(token in normalized for token in ("temp",)):
        return "diagnostic"
    if any(token in normalized for token in ("data", "setup", "input", "support")):
        return "reference"
    if any(token in normalized for token in ("cit", "dt", "ptr", "tax", "nol", "lease", "va")):
        return "calculation"
    return "data"


def _load_inventory(file_reference: str, db_path: str | None = None) -> list[dict]:
    """Load workbook inventory records from the current schema store and memo store."""
    conn = get_db_connection(db_path)
    try:
        fingerprints = load_schema_fingerprint(conn, file_reference)
        memos_by_sheet = {memo["sheet_name"]: memo for memo in load_all_memos(file_reference, db_path=db_path)}
        records = []

        for fingerprint in fingerprints:
            sheet_name = fingerprint["sheet_name"]
            memo = memos_by_sheet.get(sheet_name)
            table_name = resolve_table_name(conn, fingerprint)
            headers = json.loads(fingerprint.get("raw_headers", "[]"))
            samples = get_sample_rows(conn, table_name, n=3)

            records.append(
                {
                    "fingerprint": fingerprint,
                    "sheet_name": sheet_name,
                    "row_count": int(fingerprint.get("row_count", 0) or 0),
                    "col_count": int(fingerprint.get("col_count", 0) or 0),
                    "headers": headers,
                    "samples": samples,
                    "memo": memo,
                    "entity_summary": get_sheet_entity_summary(conn, file_reference, sheet_name),
                    "sheet_type": memo["sheet_type"] if memo else _guess_sheet_type(sheet_name),
                }
            )

        return records
    finally:
        conn.close()


def _sheet_priority(record: dict, route: str) -> float:
    """Route-aware priority adjustment for candidate sheets."""
    sheet_type = record.get("sheet_type", "unknown")
    if route in SQL_LIKE_ROUTES:
        if sheet_type in {"summary", "journal", "calculation", "data"}:
            return 0.15
        if sheet_type in {"checklist", "reference"}:
            return -0.10
        if sheet_type == "diagnostic":
            return -0.20
    if route == "WORKBOOK_OVERVIEW":
        if sheet_type == "summary":
            return 0.25
        if sheet_type in {"journal", "calculation", "data"}:
            return 0.10
    return 0.0


def _record_match_bonus(question: str, record: dict, route: str) -> float:
    """Add memo-aware lexical relevance on top of embedding-based ranking."""
    terms = _lookup_terms_for_question(question)
    if not terms:
        return 0.0

    memo = record.get("memo") or {}
    candidate_parts = [
        record.get("sheet_name", ""),
        " ".join(str(header) for header in record.get("headers", [])[:20]),
        memo.get("narrative", ""),
        memo.get("analyst_notes", ""),
        " ".join(str(item.get("label", "")) for item in memo.get("key_figures", [])),
        " ".join(str(item.get("value", "")) for item in memo.get("key_figures", [])),
        " ".join(str(item) for item in memo.get("cross_sheet_refs", [])),
        " ".join(str(item) for item in memo.get("anomalies", [])),
    ]

    for sample in record.get("samples", [])[:3]:
        candidate_parts.append(
            " ".join(
                f"{key} {value}" for key, value in sample.items() if value not in (None, "")
            )
        )

    candidate_text = _normalize_text(" ".join(candidate_parts))
    overlap = sum(1 for term in terms if term and term in candidate_text)
    if not overlap:
        return 0.0

    bonus = min(0.35, overlap * 0.06)
    if route in {"WORKBOOK_OVERVIEW", "SHEET_NAVIGATION"} and memo.get("narrative"):
        bonus += 0.05
    if route in SQL_LIKE_ROUTES and memo.get("key_figures"):
        bonus += 0.04
    return bonus


def _plan(question: str, route: str, records: list[dict]) -> dict:
    """Build a deterministic analyst plan from the current workbook inventory."""
    if route == "SHEET_NAVIGATION":
        return {
            "route": route,
            "relevant_sheets": [record["sheet_name"] for record in records],
            "sql_queries_needed": False,
            "plan_summary": "Ich liste die vorhandenen Blaetter und ihren wahrscheinlichen Zweck auf.",
        }

    if route == "WORKBOOK_OVERVIEW":
        overview_candidates = sorted(
            records,
            key=lambda record: (
                _sheet_priority(record, route) + _record_match_bonus(question, record, route),
                bool((record.get("memo") or {}).get("narrative")),
                record.get("row_count", 0),
            ),
            reverse=True,
        )
        relevant = [record["sheet_name"] for record in overview_candidates[:6]]
        return {
            "route": route,
            "relevant_sheets": relevant,
            "sql_queries_needed": False,
            "plan_summary": "Ich fokussiere mich zuerst auf Uebersichts- und Hauptblaetter, um den Inhalt der Datei kompakt zusammenzufassen.",
        }

    ranked = rank_sheet_candidates(
        question,
        [record["fingerprint"] for record in records],
        top_k=5,
    )
    record_by_name = {record["sheet_name"]: record for record in records}
    reranked = sorted(
        ranked,
        key=lambda item: (
            item["score"]
            + _sheet_priority(record_by_name[item["sheet_name"]], route)
            + _record_match_bonus(question, record_by_name[item["sheet_name"]], route)
        ),
        reverse=True,
    )
    candidate_limit = 5 if route in SQL_LIKE_ROUTES else 3
    relevant_sheets = [item["sheet_name"] for item in reranked[:candidate_limit]]

    summaries = {
        "SQL_LOOKUP": "Ich pruefe zuerst die wahrscheinlichsten fachlichen Blaetter und lasse SQL ueber mehrere Kandidaten laufen, bis ein belastbarer Treffer vorliegt.",
        "SQL_AGGREGATION": "Ich suche in den wichtigsten numerischen Blaettern nach einer aggregierbaren Kennzahl und pruefe bei Bedarf weitere Kandidaten.",
        "EXPLAIN_FIGURE": "Ich suche die Blaetter, die die Kennzahl am ehesten tragen oder herleiten, und kombiniere SQL mit Blattkontext.",
        "DISCREPANCY": "Ich vergleiche die wahrscheinlich relevanten Uebersichts- und Detailblaetter auf Abweichungen.",
        "PERIOD_COMPARISON": "Ich fokussiere mich auf Blaetter mit Perioden- oder Jahresbezug und vergleiche die relevanten Kandidaten.",
        "RAG_SYNTHESIS": "Ich nutze die wahrscheinlich relevanten Blaetter als Kontext und falle bei Bedarf auf die bestehende Dokumentensuche zurueck.",
    }

    return {
        "route": route,
        "relevant_sheets": relevant_sheets,
        "sql_queries_needed": route in SQL_LIKE_ROUTES,
        "plan_summary": summaries.get(route, "Ich pruefe zuerst die naheliegendsten Blaetter und beantworte die Frage auf Basis des gefundenen Kontexts."),
    }


def _build_sheet_context(record: dict) -> str:
    """Build a reasoning context block for one sheet."""
    sheet_name = record["sheet_name"]
    memo = record.get("memo")
    entity_summary = record.get("entity_summary") or {}
    entity_line = (
        f"Entitaeten: Unternehmen={entity_summary.get('company_name') or '-'}, "
        f"Jahr={entity_summary.get('fiscal_year') or '-'}, "
        f"Periode={entity_summary.get('period') or '-'}, "
        f"Validierte Figuren={len(entity_summary.get('validated_figures', []))}"
    )
    if memo:
        key_figures = ", ".join(
            f"{item.get('label', '')}: {item.get('value', '')}"
            for item in memo.get("key_figures", [])
            if item.get("label") or item.get("value")
        ) or "Keine markanten Kennzahlen."
        anomalies = "; ".join(memo.get("anomalies", [])) or "Keine Auffaelligkeiten notiert."
        cross_refs = ", ".join(memo.get("cross_sheet_refs", [])) or "Keine Querverweise."
        return (
            f"Blatt {sheet_name} [{memo.get('sheet_type', record.get('sheet_type', 'unknown'))}]\n"
            f"Narrativ: {memo.get('narrative', '')}\n"
            f"Kennzahlen: {key_figures}\n"
            f"{entity_line}\n"
            f"Auffaelligkeiten: {anomalies}\n"
            f"Querverweise: {cross_refs}\n"
            f"Analystenhinweis: {memo.get('analyst_notes', '')}"
        )

    header_preview = ", ".join(record.get("headers", [])[:8]) or "Keine Header verfuegbar"
    sample_preview = []
    for sample in record.get("samples", [])[:2]:
        rendered = ", ".join(
            f"{key}: {value}" for key, value in sample.items() if value not in (None, "")
        )
        if rendered:
            sample_preview.append(rendered)

    return (
        f"Blatt {sheet_name} [{record.get('sheet_type', 'unknown')}]\n"
        f"Zeilen: {record.get('row_count', 0)}, Spalten: {record.get('col_count', 0)}\n"
        f"{entity_line}\n"
        f"Header: {header_preview}\n"
        f"Beispielwerte: {' | '.join(sample_preview) if sample_preview else 'Keine Beispielwerte verfuegbar.'}"
    )


def _build_file_fact_context(
    file_reference: str,
    question: str,
    selected_records: list[dict],
    db_path: str | None = None,
) -> str:
    """Build compact workbook/entity/fact context for analyst reasoning routes."""
    relevant_lookup = {record["sheet_name"].casefold() for record in selected_records}
    try:
        conn = get_db_connection(db_path)
    except Exception as exc:
        logger.warning("Fakten-/Entitaetskontext konnte nicht geladen werden: %s", exc)
        return ""

    try:
        file_summary = get_file_index_summary(conn, file_reference)
        entity_hits = get_question_numeric_entities(conn, file_reference, question, limit=12)
        canonical_fact_rows = _load_canonical_fact_rows(
            conn,
            file_reference,
            question,
            selected_records,
            file_summary,
        )
    finally:
        conn.close()

    lines: list[str] = []
    if file_summary:
        lines.append(
            "Dateikontext: "
            f"Datei={file_summary.get('file_name') or Path(file_reference).name}, "
            f"Unternehmen={file_summary.get('company_name') or '-'}, "
            f"Jahr={file_summary.get('fiscal_year') or '-'}, "
            f"Periode={file_summary.get('period') or '-'}, "
            f"Blaetter={file_summary.get('sheet_count', 0)}, "
            f"Entitaeten={file_summary.get('entity_count', 0)}, "
            f"ValidierteFiguren={'ja' if file_summary.get('has_validated_figures') else 'nein'}"
        )

    filtered_hits = [
        hit for hit in entity_hits
        if not relevant_lookup or hit.get("sheet_name", "").casefold() in relevant_lookup
    ]
    if filtered_hits:
        lines.append("Relevante Zahlen-/Entitaetshinweise:")
        for hit in filtered_hits[:8]:
            value_text = format_german_number(hit.get("numeric_value"))
            lines.append(
                "- "
                f"{hit.get('sheet_name', '')}: {hit.get('entity_type', '')} {value_text}"
                f" | Spalte={hit.get('column_name', '') or '-'}"
                f" | Zeile={hit.get('row_index', '') or '-'}"
                f" | Unternehmen={hit.get('company_name', '') or '-'}"
                f" | Jahr={hit.get('fiscal_year', '') or '-'}"
                f" | Periode={hit.get('period', '') or '-'}"
            )

    if canonical_fact_rows:
        lines.append("Relevante kanonische Fakten:")
        for row in canonical_fact_rows:
            value_text = (
                format_german_number(row.get("value_numeric"))
                if row.get("value_numeric") is not None
                else str(row.get("value_text", "") or "").strip()
            ) or "-"
            label_text = (
                str(row.get("label_text", "") or "").strip()
                or str(row.get("header_text", "") or "").strip()
                or str(row.get("section_title", "") or "").strip()
                or str(row.get("source_cell_ref", "") or "").strip()
                or "-"
            )
            detail_parts = [
                f"{row.get('sheet_name', '')}: {label_text} = {value_text}",
            ]
            if row.get("header_text") and row.get("header_text") != label_text:
                detail_parts.append(f"Header={row.get('header_text')}")
            if row.get("period_text"):
                detail_parts.append(f"Periode={row.get('period_text')}")
            if row.get("section_title") and row.get("section_title") != label_text:
                detail_parts.append(f"Bereich={row.get('section_title')}")
            if row.get("total_kind"):
                detail_parts.append(f"total_kind={row.get('total_kind')}")
            if row.get("source_cell_ref"):
                detail_parts.append(f"Zelle={row.get('source_cell_ref')}")
            lines.append("- " + " | ".join(detail_parts))

    return "\n".join(lines).strip()


def _load_canonical_fact_rows(
    conn,
    file_reference: str,
    question: str,
    selected_records: list[dict],
    file_summary: dict,
    limit: int = 8,
) -> list[dict]:
    """Load a compact set of workbook canonical facts for analyst prompt context."""
    relevant_sheets = sorted(
        {
            str(record.get("sheet_name", "")).strip()
            for record in selected_records
            if str(record.get("sheet_name", "")).strip()
        }
    )
    file_path = str(file_summary.get("file_path", "") or "").strip()
    file_name = str(file_summary.get("file_name", "") or Path(file_reference).name).strip()

    file_filters = []
    params: list[object] = []
    if file_path:
        file_filters.append("file_path = ?")
        params.append(file_path)
    if file_name:
        file_filters.append("file_name = ?")
        params.append(file_name)
    if not file_filters:
        return []

    query = (
        "SELECT sheet_name, source_cell_ref, label_text, header_text, period_text, "
        "section_title, value_numeric, value_text, total_kind, confidence "
        "FROM workbook_canonical_facts "
        f"WHERE ({' OR '.join(file_filters)})"
    )
    if relevant_sheets:
        placeholders = ", ".join("?" for _ in relevant_sheets)
        query += f" AND sheet_name IN ({placeholders})"
        params.extend(relevant_sheets)
    query += " ORDER BY confidence DESC, row_index ASC, column_index ASC LIMIT 200"

    try:
        cursor = conn.execute(query, params)
    except Exception as exc:
        logger.warning("Kanonische Fakten konnten nicht geladen werden: %s", exc)
        return []

    columns = [desc[0] for desc in (cursor.description or [])]
    rows = [dict(zip(columns, result_row)) for result_row in cursor.fetchall()]
    if not rows:
        return []
    if any(str(row.get("total_kind", "")) == "explicit_total" for row in rows):
        rows = [
            row
            for row in rows
            if str(row.get("total_kind", "")) != "heuristic_total"
        ]

    question_terms = {term for term in _lookup_terms_for_question(question) if len(term) >= 3}
    total_intent_terms = {"total", "sum", "summe", "gesamt", "insgesamt", "subtotal", "zwischensumme"}
    has_total_intent = bool(question_terms & total_intent_terms)
    total_kind_bonus = {
        "explicit_total": 4.0,
        "section_total": 3.0,
        "subtotal": 3.0,
        "heuristic_total": 1.0,
    }

    def score(row: dict) -> tuple[float, float, float]:
        haystack = _normalize_text(
            " | ".join(
                str(row.get(key, "") or "")
                for key in ("label_text", "header_text", "period_text", "section_title", "total_kind")
            )
        )
        match_count = float(sum(1 for term in question_terms if term in haystack))
        if has_total_intent:
            total_bonus = total_kind_bonus.get(str(row.get("total_kind", "") or ""), 0.0)
        else:
            total_bonus = 0.5 if row.get("total_kind") else 0.0
        return (
            match_count,
            total_bonus,
            float(row.get("confidence") or 0.0),
        )

    rows.sort(key=score, reverse=True)
    return rows[:limit]


def _build_inventory_text(records: list[dict]) -> str:
    """Build a compact workbook inventory summary."""
    lines = []
    for record in records:
        headers = ", ".join(record.get("headers", [])[:5]) or "Keine Header"
        lines.append(
            f"- {record['sheet_name']} [{record.get('sheet_type', 'unknown')}] "
            f"{record.get('row_count', 0)}x{record.get('col_count', 0)} | {headers}"
        )
    return "\n".join(lines)


def _sheet_purpose(record: dict) -> str:
    """Return a short human-readable purpose string for one sheet."""
    memo = record.get("memo") or {}
    narrative = str(memo.get("narrative", "")).strip()
    if narrative:
        first_sentence = re.split(r"(?<=[.!?])\s+", narrative, maxsplit=1)[0].strip()
        if first_sentence:
            return first_sentence

    sheet_type = record.get("sheet_type", "unknown")
    type_map = {
        "summary": "wahrscheinlich ein Uebersichtsblatt",
        "journal": "wahrscheinlich ein Buchungs- oder Journalblatt",
        "checklist": "wahrscheinlich ein Checklisten- oder Review-Blatt",
        "diagnostic": "wahrscheinlich ein Diagnose- oder Temp-Blatt",
        "reference": "wahrscheinlich ein Referenz- oder Input-Blatt",
        "calculation": "wahrscheinlich ein Rechen- oder Steuermodell-Blatt",
        "data": "wahrscheinlich ein Datenblatt",
    }
    return type_map.get(sheet_type, "wahrscheinlicher Blattzweck unbekannt")


def _lookup_terms_for_question(question: str) -> set[str]:
    """Map common German finance questions to sheet-search terms."""
    normalized = _normalize_text(question)
    terms = set(re.findall(r"[a-z0-9]+", normalized))

    if {"gewinn", "profit"} & terms:
        terms.update({"gain", "income", "earnings", "profit", "result"})
    if {"steuer", "tax"} & terms:
        terms.update({"tax", "deferred", "current", "credit"})
    if {"verlust", "loss"} & terms:
        terms.update({"loss"})

    return terms


def _heuristic_numeric_lookup(question: str, records: list[dict]) -> tuple[str | None, list[str]]:
    """Find a likely numeric answer from sample rows when SQL could not return one."""
    target_terms = _lookup_terms_for_question(question)
    if not target_terms:
        return None, []

    best_match: dict | None = None
    noisy_numeric_keys = (
        "sap",
        "account",
        "number",
        "period",
        "currency",
        "prepared",
        "reviewed",
        "date",
    )

    for record in records:
        sheet_name = record["sheet_name"]
        sheet_text = _normalize_text(sheet_name)
        sheet_score = 0.0
        if any(term in sheet_text for term in target_terms):
            sheet_score += 1.0

        for sample in record.get("samples", [])[:5]:
            text_hits = 0
            label = None
            numeric_candidates: list[tuple[float, float]] = []

            for key, value in sample.items():
                key_text = _normalize_text(key)
                value_text = _normalize_text("" if value is None else value)
                key_match = any(term in key_text for term in target_terms)
                value_match = any(term in value_text for term in target_terms)

                if label is None and isinstance(value, str) and value.strip():
                    label = value.strip()

                if value_match:
                    text_hits += 3
                    if isinstance(value, str) and value.strip():
                        label = value.strip()
                elif key_match:
                    text_hits += 1

                coerced = _coerce_number(value)
                if coerced is not None:
                    numeric_score = 0.0
                    if any(noisy in key_text for noisy in noisy_numeric_keys):
                        numeric_score -= 2.0
                    if key_text.startswith("spalte_"):
                        numeric_score -= 0.2
                    if _coerce_number(key) is not None:
                        numeric_score += 1.0
                    if key_match:
                        numeric_score += 1.5
                    numeric_candidates.append((coerced, numeric_score))

            if not text_hits or not numeric_candidates:
                continue

            preferred_value, _ = max(
                numeric_candidates,
                key=lambda item: (
                    item[1],
                    abs(item[0]) > 0,
                    abs(item[0]),
                ),
            )
            score = sheet_score + (text_hits * 1.5) + min(1.0, len(numeric_candidates) * 0.2)
            if best_match is None or score > best_match["score"]:
                best_match = {
                    "score": score,
                    "sheet_name": sheet_name,
                    "label": label,
                    "value": preferred_value,
                }

    if not best_match:
        return None, []

    label_text = f" fuer '{best_match['label']}'" if best_match.get("label") else ""
    answer = (
        f"Ich habe im Blatt '{best_match['sheet_name']}' einen wahrscheinlichen passenden Wert{label_text} gefunden: "
        f"{format_german_number(best_match['value'])}. "
        "Das ist eine heuristische Evidenz aus den importierten Blattzeilen, nicht ein direkt bestaetigter SQL-Treffer."
    )
    return answer, [best_match["sheet_name"]]


def _bound_reasoning_context_text(
    context_text: str,
    max_chars: int = MAX_REASONING_CONTEXT_CHARS,
) -> tuple[str, dict[str, int | bool]]:
    """Bound reasoning context by keeping complete sections instead of raw truncation."""
    normalized = str(context_text or "").strip()
    sections = [part.strip() for part in re.split(r"\n{2,}", normalized) if part.strip()]

    if len(normalized) <= max_chars:
        return normalized, {
            "original_chars": len(normalized),
            "bounded_chars": len(normalized),
            "truncated": False,
            "section_count": len(sections),
        }

    if not sections:
        bounded = normalized[:max_chars].rstrip()
        return bounded, {
            "original_chars": len(normalized),
            "bounded_chars": len(bounded),
            "truncated": True,
            "section_count": 0,
        }

    marker = "[Kontext gekuerzt]"
    marker_addition = len("\n\n") + len(marker)
    bounded_sections: list[str] = []
    skipped_sections = False

    for index, section in enumerate(sections):
        if len(section) > max_chars:
            skipped_sections = True
            continue

        candidate_sections = bounded_sections + [section]
        candidate_text = "\n\n".join(candidate_sections)
        has_more_sections = index < (len(sections) - 1)
        needs_marker = skipped_sections or has_more_sections
        reserved_chars = marker_addition if needs_marker else 0

        if len(candidate_text) + reserved_chars <= max_chars:
            bounded_sections.append(section)
        else:
            skipped_sections = True

    truncated = skipped_sections or (len(bounded_sections) < len(sections))
    if not bounded_sections:
        clipped = normalized[: max(0, max_chars - marker_addition)].rstrip()
        bounded = "\n\n".join(part for part in (clipped, marker) if part)
        return bounded, {
            "original_chars": len(normalized),
            "bounded_chars": len(bounded),
            "truncated": True,
            "section_count": len(sections),
        }

    if truncated:
        while bounded_sections:
            candidate_text = "\n\n".join(bounded_sections)
            if len(candidate_text) + marker_addition <= max_chars:
                break
            bounded_sections.pop()
        if bounded_sections:
            bounded = "\n\n".join(bounded_sections + [marker])
        else:
            clipped = normalized[: max(0, max_chars - marker_addition)].rstrip()
            bounded = "\n\n".join(part for part in (clipped, marker) if part)
    else:
        bounded = "\n\n".join(bounded_sections)

    return bounded, {
        "original_chars": len(normalized),
        "bounded_chars": len(bounded),
        "truncated": truncated,
        "section_count": len(sections),
    }


def _reason_over_context(
    question: str,
    route: str,
    context_text: str,
    sql_result: Optional[dict] = None,
) -> str:
    """Use the reasoning model to synthesize an analyst answer from context."""
    bounded_context_text, _ = _bound_reasoning_context_text(context_text)
    sql_section = ""
    if sql_result and sql_result.get("result_rows"):
        sql_section = (
            "\nSQL-Ergebnis:\n"
            + json.dumps(sql_result["result_rows"][:10], ensure_ascii=False, indent=2, default=str)
        )

    system = (
        "Du bist ein praeziser Assistent fuer deutsche Steuerberater. "
        "Antworte nur auf Basis des bereitgestellten Workbook-Kontexts. "
        "Wenn etwas unklar ist, sage es offen. "
        "Verweise auf Blattnamen, wenn sie fuer die Antwort wichtig sind."
    )
    prompt = (
        f"Route: {route}\n"
        f"Frage: {question}\n\n"
        f"Workbook-Kontext:\n{bounded_context_text}\n"
        f"{sql_section}\n\n"
        "Antwort auf Deutsch:"
    )
    return _ollama_generate(prompt, system)


def _deep_reason_over_context(
    question: str,
    route: str,
    context_text: str,
    sql_result: Optional[dict] = None,
) -> str:
    """
    Call the configured reasoning model for routes that require cross-sheet synthesis.
    Strips <think>...</think> blocks from deepseek-style output.
    Falls back to _reason_over_context() on timeout or any exception.
    Never raises.
    """
    _deep_reason_over_context.last_fallback_used = False
    _deep_reason_over_context.last_model_used = None
    bounded_context_text, context_budget = _bound_reasoning_context_text(context_text)

    sql_section = ""
    if sql_result and sql_result.get("result_rows"):
        sql_section = (
            "\nSQL-Ergebnis:\n"
            + json.dumps(sql_result["result_rows"][:10], ensure_ascii=False, indent=2, default=str)
        )

    base_system = (
        "Du bist ein praeziser Assistent fuer deutsche Steuerberater. "
        "Antworte nur auf Basis des bereitgestellten Workbook-Kontexts. "
        "Wenn etwas unklar ist, sage es offen. "
        "Verweise auf Blattnamen, wenn sie fuer die Antwort wichtig sind."
    )
    route_addenda = {
        "DISCREPANCY": (
            " SPEZIALAUFGABE: Suche aktiv nach Unstimmigkeiten, Widerspruechen und "
            "Inkonsistenzen zwischen den Blaettern. Benenne sie explizit mit Blattnamen "
            "und konkreten Werten."
        ),
        "PERIOD_COMPARISON": (
            " SPEZIALAUFGABE: Vergleiche systematisch Kennzahlen zwischen den Zeitperioden. "
            "Zeige Veraenderungen, Trends und auffaellige Abweichungen mit konkreten Zahlen."
        ),
        "EXPLAIN_FIGURE": (
            " SPEZIALAUFGABE: Erklaere woher die genannte Kennzahl stammt, welche Blaetter "
            "sie beeinflussen und wie sie berechnet wird. Verweise auf konkrete Blattnamen und Werte."
        ),
    }
    prompt = (
        f"Route: {route}\n"
        f"Frage: {question}\n\n"
        f"Workbook-Kontext:\n{bounded_context_text}\n"
        f"{sql_section}\n\n"
        "Antwort auf Deutsch:"
    )

    try:
        try:
            reasoning_model = get_reasoning_model()
        except Exception as exc:
            raise RuntimeError(f"Reasoning-Modell konnte nicht geladen werden: {exc}") from exc

        if not reasoning_model or not str(reasoning_model).strip():
            raise RuntimeError("Kein Reasoning-Modell konfiguriert.")
        _deep_reason_over_context.last_model_used = str(reasoning_model).strip()

        log_runtime_event(
            "analyst_agent",
            "deep_reason_over_context",
            "ollama_local",
            {
                "model": reasoning_model,
                "route": route,
                "timeout": DEEP_REASON_TIMEOUT,
                "has_sql_context": bool(sql_result and sql_result.get("result_rows")),
                "context_chars": context_budget["original_chars"],
                "bounded_context_chars": context_budget["bounded_chars"],
                "context_truncated": context_budget["truncated"],
            },
        )

        # Explicit window and a fit check, like every other generate call:
        # this one sent neither, so a long context could be cut by the server
        # with no error. A cut now raises and takes the fallback below.
        num_ctx = get_num_ctx()
        response = requests.post(
            f"{get_ollama_url()}/api/generate",
            json={
                "model": reasoning_model,
                "system": base_system + route_addenda.get(route, ""),
                "prompt": prompt,
                "stream": False,
                "options": {
                    "temperature": 0.1,
                    "num_predict": 2048,
                    "num_ctx": num_ctx,
                },
                **think_field(),
            },
            timeout=DEEP_REASON_TIMEOUT,
        )
        response.raise_for_status()
        body = response.json()
        assert_prompt_fit(body, num_ctx, "analyst.deep_reason_over_context")
        raw = body.get("response", "").strip()
        cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
        return cleaned or _reason_over_context(question, route, bounded_context_text, sql_result=sql_result)
    except requests.exceptions.Timeout:
        logger.warning("Deep-Reasoning-Timeout fuer Route '%s' - Fallback auf Standard-Synthese.", route)
    except Exception as exc:
        logger.warning("Deep-Reasoning fehlgeschlagen fuer Route '%s': %s", route, exc)

    _deep_reason_over_context.last_fallback_used = True
    try:
        return _reason_over_context(question, route, bounded_context_text, sql_result=sql_result)
    except Exception as exc:
        logger.warning("Standard-Synthese nach Deep-Fallback fehlgeschlagen: %s", exc)
        return (
            "Ich konnte die Frage nicht mit dem erweiterten Analysepfad beantworten. "
            "Bitte formulieren Sie die Frage etwas konkreter oder nennen Sie die betroffenen Blaetter."
        )


_deep_reason_over_context.last_fallback_used = False
_deep_reason_over_context.last_model_used = None


def _answer_sheet_navigation(records: list[dict]) -> str:
    """Return a deterministic tab overview."""
    total = len(records)
    lines = [f"Die Datei enthaelt {total} Blaetter."]
    for record in records:
        lines.append(
            f"- {record['sheet_name']} ({record.get('sheet_type', 'unknown')}, "
            f"{record.get('row_count', 0)} Zeilen, {record.get('col_count', 0)} Spalten): "
            f"{_sheet_purpose(record)}"
        )
    return "\n".join(lines)


def _overview_fact_label(row: dict) -> str:
    """Return the most informative deterministic fact label for overview fallback."""
    return (
        str(row.get("label_text", "") or "").strip()
        or str(row.get("header_text", "") or "").strip()
        or str(row.get("section_title", "") or "").strip()
        or str(row.get("source_cell_ref", "") or "").strip()
        or "-"
    )


def _fallback_overview(
    selected_records: list[dict],
    all_records: list[dict],
    fact_rows: list[dict] | None = None,
) -> str:
    """Return a bounded deterministic workbook overview when synthesis is unavailable."""
    consulted_records = selected_records[:3]
    consulted_names = [record["sheet_name"] for record in selected_records if record.get("sheet_name")]

    if not consulted_records:
        return (
            f"Die Datei enthaelt insgesamt {len(all_records)} Blaetter. "
            "Fuer die Kurzsicht standen keine belastbaren konsultierten Blaetter zur Verfuegung."
        )

    lines = [
        (
            f"Die Datei enthaelt insgesamt {len(all_records)} Blaetter. "
            f"Fuer diese Kurzsicht wurden {len(selected_records)} konsultierte Blaetter verwendet: "
            f"{', '.join(consulted_names[:3])}"
            + (f" sowie {', '.join(consulted_names[3:5])}" if len(consulted_names) > 3 else "")
            + "."
        )
    ]

    for record in consulted_records:
        headers = [
            str(header).strip()
            for header in (record.get("headers", []) or [])
            if str(header).strip()
        ]
        header_preview = ", ".join(headers[:3]) or "keine Header"
        lines.append(
            f"- {record['sheet_name']} [{record.get('sheet_type', 'unknown')}] "
            f"{record.get('row_count', 0)}x{record.get('col_count', 0)}: "
            f"{_sheet_purpose(record)}. Header: {header_preview}."
        )

    rendered_fact_rows: list[str] = []
    seen_fact_keys: set[tuple[str, str]] = set()
    relevant_lookup = {record["sheet_name"].casefold() for record in selected_records}
    for row in fact_rows or []:
        sheet_name = str(row.get("sheet_name", "") or "").strip()
        source_cell_ref = str(row.get("source_cell_ref", "") or "").strip()
        key = (sheet_name, source_cell_ref)
        if key in seen_fact_keys:
            continue
        if relevant_lookup and sheet_name.casefold() not in relevant_lookup:
            continue
        seen_fact_keys.add(key)
        value_text = (
            format_german_number(row.get("value_numeric"))
            if row.get("value_numeric") is not None
            else str(row.get("value_text", "") or "").strip()
        ) or "-"
        rendered_fact_rows.append(
            f"{sheet_name} {source_cell_ref or '-'}: {_overview_fact_label(row)} = {value_text}"
        )
        if len(rendered_fact_rows) >= 3:
            break

    if rendered_fact_rows:
        lines.append("Belegte Fakten: " + "; ".join(rendered_fact_rows) + ".")

    return "\n".join(lines)


def _fact_row_value_text(row: dict) -> str:
    """Render one fact/sql row value for deterministic fallback text."""
    value_numeric = row.get("value_numeric")
    if value_numeric is not None:
        return str(format_german_number(value_numeric))

    value_text = str(row.get("value_text", "") or "").strip()
    if value_text:
        return value_text

    for key, value in row.items():
        if key.startswith("_") or key in {
            "sheet_name",
            "source_cell_ref",
            "confidence",
            "flagged",
            "flag_reason",
            "formula_text",
        }:
            continue
        if value not in (None, ""):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(format_german_number(value))
            return str(value).strip()
    return "-"


def _fallback_explain_figure(
    selected_records: list[dict],
    sql_result: dict | None,
    fact_rows: list[dict] | None = None,
) -> str:
    """Return a bounded deterministic EXPLAIN_FIGURE answer when reasoning fails."""
    consulted_names = [
        str(record.get("sheet_name", "")).strip()
        for record in selected_records
        if str(record.get("sheet_name", "")).strip()
    ]
    sql_rows = list((sql_result or {}).get("result_rows") or [])
    primary_row = sql_rows[0] if sql_rows else ((fact_rows or [None])[0])

    if primary_row is None:
        return (
            "Ich konnte die Kennzahl nicht ueber den Deep-Reasoning-Pfad erklaeren. "
            "Konsultierte Blaetter: "
            + (", ".join(consulted_names[:3]) if consulted_names else "keine")
            + "."
        )

    primary_sheet = (
        str(primary_row.get("sheet_name", "") or "").strip()
        or str((sql_result or {}).get("selected_sheet", "") or "").strip()
        or (consulted_names[0] if consulted_names else "-")
    )
    primary_cell = str(primary_row.get("source_cell_ref", "") or "").strip()
    primary_label = _overview_fact_label(primary_row)
    primary_value = _fact_row_value_text(primary_row)

    lines = [
        (
            f"Die erklaerte Kennzahl liegt auf Blatt {primary_sheet}"
            + (f" in Zelle {primary_cell}" if primary_cell else "")
            + f" und betraegt {primary_value}."
        )
    ]
    if primary_label not in {"-", primary_cell, ""}:
        lines.append(f"Bezug: {primary_label}.")

    if consulted_names:
        lines.append(
            "Konsultierte Blaetter: "
            + ", ".join(consulted_names[:3])
            + (f" sowie {', '.join(consulted_names[3:5])}" if len(consulted_names) > 3 else "")
            + "."
        )

    support_parts: list[str] = []
    seen_keys: set[tuple[str, str]] = {
        (
            primary_sheet,
            primary_cell,
        )
    }
    for row in fact_rows or []:
        sheet_name = str(row.get("sheet_name", "") or "").strip()
        source_cell_ref = str(row.get("source_cell_ref", "") or "").strip()
        key = (sheet_name, source_cell_ref)
        if key in seen_keys:
            continue
        if consulted_names and sheet_name and sheet_name not in consulted_names:
            continue
        seen_keys.add(key)
        support_parts.append(
            f"{sheet_name} {source_cell_ref or '-'}: {_overview_fact_label(row)} = {_fact_row_value_text(row)}"
        )
        if len(support_parts) >= 2:
            break

    if support_parts:
        lines.append("Belegte Fakten: " + "; ".join(support_parts) + ".")

    return "\n".join(lines)


def ask(question: str, file_reference: str) -> dict:
    """
    Main analyst entry point. Returns the same base shape as the legacy agent,
    plus analyst_plan and sheets_consulted.
    """
    result = {
        "answer": None,
        "route_used": None,
        "fallback_used": False,
        "warning_state": False,
        "hybrid_mode": False,
        "sql_result": None,
        "source_workbook": None,
        "source_sheets": [],
        "source_cell_refs": [],
        "confidence": None,
        "rag_chunks_used": 0,
        "clarification_needed": False,
        "clarification_question": None,
        "error": None,
        "sheets_consulted": [],
        "analyst_plan": "",
        "ambiguity_response": None,
    }

    if not question or not question.strip():
        result["answer"] = "Bitte stellen Sie eine Frage zu den geladenen Dokumenten."
        result["error"] = "Leere Frage."
        result["source_workbook"] = str(file_reference or "").strip() or None
        result["source_sheets"] = []
        result["source_cell_refs"] = []
        result["confidence"] = None
        result["fallback_used"] = False
        result["warning_state"] = False
        return result

    if not file_reference or not file_reference.strip():
        result["answer"] = "Bitte laden Sie zuerst eine Excel-Datei."
        result["error"] = "Keine Datei angegeben."
        result["source_workbook"] = None
        result["source_sheets"] = []
        result["source_cell_refs"] = []
        result["confidence"] = None
        result["fallback_used"] = False
        result["warning_state"] = False
        return result

    classification = classify_query(question)
    route = classification["route"]
    result["route_used"] = route

    if classification.get("clarification_needed"):
        result["clarification_needed"] = True
        result["clarification_question"] = classification.get(
            "clarification_question",
            "Koennten Sie Ihre Frage bitte praezisieren?",
        )
        result["answer"] = result["clarification_question"]
        result["source_workbook"] = str(file_reference or "").strip() or Path(file_reference).name
        result["source_sheets"] = []
        result["source_cell_refs"] = []
        result["confidence"] = None
        result["fallback_used"] = False
        result["warning_state"] = False
        return result

    if route == "FORMULA_EXPLANATION":
        legacy_result = legacy_ask(question, file_reference)
        return _finalize_legacy_result(
            legacy_result,
            file_reference=file_reference,
            route_prefix=route,
            fallback_used=False,
            analyst_plan="Formelfrage - direkter Formelpfad wurde verwendet.",
        )

    try:
        records = _load_inventory(file_reference)
    except Exception as exc:
        logger.warning("Inventar konnte nicht geladen werden: %s", exc)
        legacy_result = legacy_ask(question, file_reference)
        return _finalize_legacy_result(
            legacy_result,
            file_reference=file_reference,
            route_prefix=route,
            fallback_used=True,
            analyst_plan=f"Fallback auf Legacy-Agent wegen Inventarfehler: {exc}",
            force_warning_state=True,
        )

    if not records:
        legacy_result = legacy_ask(question, file_reference)
        return _finalize_legacy_result(
            legacy_result,
            file_reference=file_reference,
            route_prefix=route,
            fallback_used=True,
            analyst_plan="Fallback auf Legacy-Agent - kein Workbook-Inventar verfuegbar.",
            force_warning_state=True,
        )

    plan = _plan(question, route, records)
    result["analyst_plan"] = plan["plan_summary"]
    result["sheets_consulted"] = plan["relevant_sheets"]
    result["source_workbook"] = str(file_reference or "").strip() or Path(file_reference).name
    result["source_sheets"] = list(plan["relevant_sheets"] or [])

    if route == "SHEET_NAVIGATION":
        result["answer"] = _answer_sheet_navigation(records)
        return result

    if route == "WORKBOOK_OVERVIEW":
        relevant_lookup = {sheet.casefold() for sheet in plan["relevant_sheets"]}
        selected_records = [
            record for record in records
            if record["sheet_name"].casefold() in relevant_lookup
        ] or records[:6]
        fact_context = _build_file_fact_context(file_reference, question, selected_records)
        context_text = (
            "Workbook-Inventar:\n"
            + _build_inventory_text(selected_records)
            + (f"\n\nDatei-/Faktenkontext:\n{fact_context}" if fact_context else "")
            + "\n\nDetailkontext:\n"
            + "\n\n".join(_build_sheet_context(record) for record in selected_records)
        )
        try:
            conn = get_db_connection()
            try:
                file_summary = get_file_index_summary(conn, file_reference) or {}
                overview_fact_rows = _load_canonical_fact_rows(
                    conn,
                    file_reference,
                    question,
                    selected_records,
                    file_summary,
                )
            finally:
                conn.close()
        except Exception:
            overview_fact_rows = []
        try:
            result["answer"] = _reason_over_context(question, route, context_text)
        except Exception as exc:
            logger.warning("Overview-Synthese fehlgeschlagen: %s", exc)
            result["answer"] = _fallback_overview(selected_records, records, overview_fact_rows)
            result["fallback_used"] = True
        if overview_fact_rows:
            _attach_sql_result_provenance(
                result,
                file_reference,
                {
                    "result_rows": overview_fact_rows,
                    "selected_sheet": overview_fact_rows[0].get("sheet_name", ""),
                },
            )
        else:
            result["warning_state"] = bool(result.get("fallback_used"))
        return result

    if route in DEEP_REASON_ROUTES:
        if not plan["relevant_sheets"]:
            legacy_result = legacy_ask(question, file_reference)
            return _finalize_legacy_result(
                legacy_result,
                file_reference=file_reference,
                route_prefix=route,
                fallback_used=True,
                analyst_plan=(
                    result["analyst_plan"]
                    + " Fallback auf Legacy-Agent, weil keine relevanten Blaetter geplant wurden."
                ).strip(),
                default_source_sheets=result["sheets_consulted"],
                force_warning_state=True,
            )

        sql_result = query_excel_data(
            question,
            file_reference,
            candidate_sheet_names=plan["relevant_sheets"],
            max_candidate_sheets=max(2, len(plan["relevant_sheets"]) or 0),
        )
        result["sql_result"] = sql_result

        relevant_lookup = {sheet.casefold() for sheet in plan["relevant_sheets"]}
        selected_records = [
            record for record in records
            if record["sheet_name"].casefold() in relevant_lookup
        ]
        fact_context = _build_file_fact_context(file_reference, question, selected_records)
        try:
            conn = get_db_connection()
            try:
                file_summary = get_file_index_summary(conn, file_reference) or {}
                deep_fact_rows = _load_canonical_fact_rows(
                    conn,
                    file_reference,
                    question,
                    selected_records,
                    file_summary,
                )
            finally:
                conn.close()
        except Exception:
            deep_fact_rows = []
        context_parts = []
        if fact_context:
            context_parts.append("Datei-/Faktenkontext:\n" + fact_context)
        context_parts.extend(_build_sheet_context(record) for record in selected_records)
        context_text = "\n\n".join(part for part in context_parts if part)

        deep_sql_result = None
        if sql_result.get("success") and sql_result.get("result_count", 0) > 0:
            deep_sql_result = sql_result
            result["hybrid_mode"] = True
            _attach_sql_result_provenance(result, file_reference, deep_sql_result)
            ambiguity_response = _build_ambiguity_response(file_reference, deep_sql_result)
            if ambiguity_response is not None:
                result["answer"] = ambiguity_response.message
                result["ambiguity_response"] = ambiguity_response.to_dict()
                result["warning_state"] = True
                result["sheets_consulted"] = plan["relevant_sheets"]
                return result

        result["answer"] = _deep_reason_over_context(
            question,
            route,
            context_text,
            sql_result=deep_sql_result,
        )
        reasoning_model_label = str(
            getattr(_deep_reason_over_context, "last_model_used", "") or get_reasoning_model() or ""
        ).strip()
        result["route_used"] = (
            f"Analyst: {route} ({reasoning_model_label})"
            if reasoning_model_label
            else f"Analyst: {route}"
        )
        result["fallback_used"] = bool(getattr(_deep_reason_over_context, "last_fallback_used", False))
        if route == "EXPLAIN_FIGURE" and result["fallback_used"]:
            result["answer"] = _fallback_explain_figure(selected_records, sql_result, deep_fact_rows)
        _attach_sql_result_provenance(result, file_reference, deep_sql_result)
        result["sheets_consulted"] = plan["relevant_sheets"]
        return result

    if route in SQL_LIKE_ROUTES:
        sql_result = query_excel_data(
            question,
            file_reference,
            candidate_sheet_names=plan["relevant_sheets"],
            max_candidate_sheets=max(2, len(plan["relevant_sheets"]) or 0),
        )
        result["sql_result"] = sql_result
        if sql_result.get("attempted_sheets"):
            result["sheets_consulted"] = sql_result["attempted_sheets"]

        if sql_result.get("success") and sql_result.get("result_count", 0) > 0:
            _attach_sql_result_provenance(result, file_reference, sql_result)
            ambiguity_response = _build_ambiguity_response(file_reference, sql_result)
            if ambiguity_response is not None:
                result["answer"] = ambiguity_response.message
                result["ambiguity_response"] = ambiguity_response.to_dict()
                result["warning_state"] = True
                return result

            if route in {"SQL_LOOKUP", "SQL_AGGREGATION"}:
                result["answer"] = sql_result.get("answer_german", "Kein Ergebnis fuer diese Abfrage gefunden.")
                return result

            relevant_lookup = {sheet.casefold() for sheet in result["sheets_consulted"]}
            selected_records = [
                record for record in records
                if record["sheet_name"].casefold() in relevant_lookup
            ]
            context_text = "\n\n".join(_build_sheet_context(record) for record in selected_records)
            try:
                result["answer"] = _reason_over_context(question, route, context_text, sql_result=sql_result)
            except Exception as exc:
                logger.warning("Analystische Synthese fehlgeschlagen: %s", exc)
                result["answer"] = sql_result.get("answer_german", "Kein Ergebnis fuer diese Abfrage gefunden.")
                result["fallback_used"] = True
                result["warning_state"] = True
            return result

        consulted_lookup = {
            sheet.casefold()
            for sheet in (sql_result.get("attempted_sheets") or plan["relevant_sheets"])
        }
        selected_records = [
            record for record in records
            if record["sheet_name"].casefold() in consulted_lookup
        ]
        heuristic_answer, heuristic_sheets = _heuristic_numeric_lookup(question, selected_records)
        if heuristic_answer:
            result["answer"] = heuristic_answer
            result["fallback_used"] = True
            result["warning_state"] = True
            result["route_used"] = f"{route} -> EVIDENCE_SCAN"
            if heuristic_sheets:
                result["sheets_consulted"] = heuristic_sheets
            return result

        legacy_result = legacy_ask(question, file_reference)
        legacy_result.setdefault("sql_result", sql_result)
        return _finalize_legacy_result(
            legacy_result,
            file_reference=file_reference,
            route_prefix=route,
            fallback_used=True,
            analyst_plan=result["analyst_plan"],
            sheets_consulted=result["sheets_consulted"],
            default_source_sheets=result["sheets_consulted"],
        )

    legacy_result = legacy_ask(question, file_reference)
    return _finalize_legacy_result(
        legacy_result,
        file_reference=file_reference,
        analyst_plan=plan["plan_summary"],
        sheets_consulted=plan["relevant_sheets"],
        default_source_sheets=plan["relevant_sheets"],
    )
