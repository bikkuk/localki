"""
memo_engine.py

Generate and persist analyst-style sheet memos for imported workbooks.
These memos sit on top of the current stable ingestion layer.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import requests

from .engine_config import get_num_ctx, get_ollama_url, get_reasoning_model
from app.core.ollama_guard import assert_prompt_fit, think_field
from .query import (
    get_db_connection,
    get_sample_rows,
    load_schema_fingerprint,
    resolve_table_name,
)

MEMO_TIMEOUT_SECS = 90

CREATE_MEMO_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sheet_memos (
    file_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    sheet_name TEXT NOT NULL,
    sheet_type TEXT NOT NULL DEFAULT 'unknown',
    key_figures TEXT NOT NULL DEFAULT '[]',
    anomalies TEXT NOT NULL DEFAULT '[]',
    cross_sheet_refs TEXT NOT NULL DEFAULT '[]',
    narrative TEXT NOT NULL DEFAULT '',
    analyst_notes TEXT NOT NULL DEFAULT '',
    model_used TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name)
)
"""

BOILERPLATE_PATTERNS = [
    re.compile(r"^temp\s*\d+[a-z]?$", re.IGNORECASE),
    re.compile(r"^template\s*\d*$", re.IGNORECASE),
    re.compile(r"^instructions?$", re.IGNORECASE),
]

VALID_SHEET_TYPES = {
    "summary",
    "data",
    "journal",
    "reference",
    "checklist",
    "calculation",
    "diagnostic",
    "unknown",
}

logger = logging.getLogger("memo_engine")

MEMO_SYSTEM = """Du bist ein erfahrener Steuerberater-Assistent.
Analysiere ein einzelnes Excel-Blatt und erstelle ein kompaktes Analyseprotokoll.

Antworte nur als JSON mit diesen Feldern:
- sheet_type: summary | data | journal | reference | checklist | calculation | diagnostic | unknown
- key_figures: Liste von Objekten [{"label": "...", "value": "..."}]
- anomalies: Liste kurzer Strings
- cross_sheet_refs: Liste von Blattnamen oder Referenzen auf andere Blätter
- narrative: 2-4 Sätze, was dieses Blatt inhaltlich aussagt
- analyst_notes: kurzer Freitext, worauf ein menschlicher Analyst achten würde

Regeln:
- key_figures: maximal 8 wirklich wichtige Werte
- anomalies: maximal 5 Einträge
- narrative und analyst_notes auf Deutsch
- keine Markdown-Formatierung
- wenn etwas fehlt, verwende leere Listen oder leeren String"""


def _looks_like_path(file_reference: str) -> bool:
    """Return True when a file reference looks like a filesystem path."""
    return bool(re.search(r"[\\/]", file_reference)) or Path(file_reference).is_absolute()


def ensure_memo_table(conn: sqlite3.Connection) -> None:
    """Ensure the memo table exists."""
    conn.execute(CREATE_MEMO_TABLE_SQL)
    conn.commit()


def _is_boilerplate_sheet(fingerprint: dict) -> tuple[bool, str]:
    """Return whether a sheet should be skipped for memo generation."""
    sheet_name = fingerprint.get("sheet_name", "")
    for pattern in BOILERPLATE_PATTERNS:
        if pattern.match(sheet_name):
            return True, f"Name passt auf Boilerplate-Muster: {sheet_name}"

    row_count = int(fingerprint.get("row_count", 0) or 0)
    col_count = int(fingerprint.get("col_count", 0) or 0)
    if row_count <= 3 or col_count <= 1:
        return True, f"Zu wenig Daten ({row_count}x{col_count})"

    return False, ""


def _guess_sheet_type(sheet_name: str) -> str:
    """Infer a coarse sheet type from the sheet name."""
    normalized = str(sheet_name).casefold()
    if any(token in normalized for token in ("summary", "title", "contents")):
        return "summary"
    if "journal" in normalized:
        return "journal"
    if any(token in normalized for token in ("review", "questionnaire", "chklst")):
        return "checklist"
    if any(token in normalized for token in ("issues", "diagnostic")):
        return "diagnostic"
    if "temp" in normalized:
        return "diagnostic"
    if any(token in normalized for token in ("data", "setup", "input", "support")):
        return "reference"
    if any(token in normalized for token in ("cit", "dt", "ptr", "tax", "nol", "lease", "va")):
        return "calculation"
    return "data"


def _coerce_number(value: object) -> float | None:
    """Convert a cell value to float when it looks numeric."""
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


def _format_number(value: float) -> str:
    """Render a float in a German-friendly number format."""
    integer = abs(value - round(value)) < 1e-9
    rendered = f"{value:,.0f}" if integer else f"{value:,.2f}"
    return rendered.replace(",", "X").replace(".", ",").replace("X", ".")


def _build_fallback_memo(
    conn: sqlite3.Connection,
    fingerprint: dict,
    reason: str,
) -> dict:
    """Create a deterministic memo when model generation is unavailable."""
    sheet_name = fingerprint.get("sheet_name", "")
    sheet_type = _guess_sheet_type(sheet_name)
    row_count = int(fingerprint.get("row_count", 0) or 0)
    col_count = int(fingerprint.get("col_count", 0) or 0)
    headers = json.loads(fingerprint.get("raw_headers", "[]"))
    table_name = resolve_table_name(conn, fingerprint)
    samples = get_sample_rows(conn, table_name, n=5)

    key_figures = []
    seen_pairs: set[tuple[str, str]] = set()
    for sample in samples:
        for key, value in sample.items():
            numeric = _coerce_number(value)
            if numeric is None:
                continue
            label = str(key).strip() or "Wert"
            rendered = _format_number(numeric)
            pair = (label.casefold(), rendered)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            key_figures.append({"label": label, "value": rendered})
            if len(key_figures) >= 6:
                break
        if len(key_figures) >= 6:
            break

    anomalies = []
    if bool(fingerprint.get("has_pivot_table", 0)):
        anomalies.append("Pivot-Hinweis im Blatt erkannt.")
    if col_count >= 30:
        anomalies.append("Viele Spalten - moeglicherweise breites Rechen- oder Support-Blatt.")
    generic_headers = sum(1 for header in headers if str(header).startswith("Spalte_"))
    if generic_headers >= max(3, len(headers) // 3 if headers else 3):
        anomalies.append("Mehrere generische Spaltennamen deuten auf schwache Headerstruktur hin.")
    if reason:
        anomalies.append(f"Memo heuristisch erstellt: {reason}")

    cross_refs = []
    seen_refs: set[str] = set()
    for header in headers[:20]:
        lowered = str(header).casefold()
        for token in ("summary", "journal", "tax", "ptr", "dt", "cit", "nol", "lease"):
            if token in lowered:
                ref = token.upper() if len(token) <= 3 else token.title()
                if ref not in seen_refs:
                    seen_refs.add(ref)
                    cross_refs.append(ref)
                    if len(cross_refs) >= 5:
                        break
        if len(cross_refs) >= 5:
            break

    header_preview = ", ".join(str(header) for header in headers[:5] if str(header).strip())
    if not header_preview:
        header_preview = "keine markanten Header"

    narrative = (
        f"Das Blatt '{sheet_name}' wirkt wie ein {sheet_type}-Blatt mit {row_count} Zeilen und {col_count} Spalten. "
        f"Die wichtigsten sichtbaren Spalten sind: {header_preview}."
    )
    analyst_notes = (
        "Dieses Memo wurde ohne LLM-Freiformanalyse aus Blattstruktur und Beispielzeilen abgeleitet. "
        "Ein menschlicher Bearbeiter sollte vor allem die sichtbaren Kennzahlen und Querverweise pruefen."
    )

    return {
        "sheet_type": sheet_type,
        "key_figures": key_figures,
        "anomalies": anomalies[:5],
        "cross_sheet_refs": cross_refs[:8],
        "narrative": narrative,
        "analyst_notes": analyst_notes,
    }


def _build_sheet_snapshot(conn: sqlite3.Connection, fingerprint: dict) -> str:
    """Build a compact prompt snapshot for one sheet."""
    headers = json.loads(fingerprint.get("raw_headers", "[]"))
    semantic = json.loads(fingerprint.get("semantic_descriptions", "{}"))
    data_types = json.loads(fingerprint.get("data_types", "{}"))
    samples = get_sample_rows(conn, resolve_table_name(conn, fingerprint), n=5)

    sample_lines = []
    for index, row in enumerate(samples, 1):
        rendered = ", ".join(
            f"{key}: {value}" for key, value in row.items() if value not in (None, "")
        )
        if rendered:
            sample_lines.append(f"Zeile {index}: {rendered}")

    semantic_lines = []
    for header in headers[:20]:
        description = semantic.get(header, "")
        dtype = data_types.get(header, "")
        semantic_lines.append(f"- {header} ({dtype}): {description}")

    return (
        f"Datei: {fingerprint.get('file_name', '')}\n"
        f"Blatt: {fingerprint.get('sheet_name', '')}\n"
        f"Zeilen: {fingerprint.get('row_count', 0)}\n"
        f"Spalten: {fingerprint.get('col_count', 0)}\n"
        f"Pivot-Hinweis: {bool(fingerprint.get('has_pivot_table', 0))}\n"
        "Spaltenbeschreibung:\n"
        + "\n".join(semantic_lines)
        + "\n\nBeispielzeilen:\n"
        + ("\n".join(sample_lines) if sample_lines else "Keine Beispielzeilen verfuegbar.")
    )


def _extract_json(raw: str) -> dict:
    """Extract the first JSON object from a model response."""
    cleaned = raw.strip()
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.DOTALL | re.IGNORECASE).strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        cleaned = match.group(0)

    return json.loads(cleaned)


def _normalize_memo(memo: dict) -> dict:
    """Normalize memo output into a stable shape."""
    sheet_type = str(memo.get("sheet_type", "unknown")).strip().lower() or "unknown"
    if sheet_type not in VALID_SHEET_TYPES:
        sheet_type = "unknown"

    key_figures = memo.get("key_figures", [])
    if not isinstance(key_figures, list):
        key_figures = []
    normalized_figures = []
    for item in key_figures[:8]:
        if isinstance(item, dict):
            label = str(item.get("label", "")).strip()
            value = str(item.get("value", "")).strip()
            if label or value:
                normalized_figures.append({"label": label, "value": value})

    anomalies = memo.get("anomalies", [])
    if not isinstance(anomalies, list):
        anomalies = []
    anomalies = [str(item).strip() for item in anomalies[:5] if str(item).strip()]

    cross_refs = memo.get("cross_sheet_refs", [])
    if not isinstance(cross_refs, list):
        cross_refs = []
    cross_refs = [str(item).strip() for item in cross_refs[:8] if str(item).strip()]

    return {
        "sheet_type": sheet_type,
        "key_figures": normalized_figures,
        "anomalies": anomalies,
        "cross_sheet_refs": cross_refs,
        "narrative": str(memo.get("narrative", "")).strip(),
        "analyst_notes": str(memo.get("analyst_notes", "")).strip(),
    }


def _call_memo_model(sheet_snapshot: str) -> dict:
    """Call Ollama to generate a memo."""
    num_ctx = get_num_ctx()
    payload = {
        "model": get_reasoning_model(),
        "prompt": f"Analysiere dieses Blatt und gib nur JSON zurueck.\n\n{sheet_snapshot}",
        "system": MEMO_SYSTEM,
        "stream": False,
        "options": {
            "temperature": 0.1,
            "num_predict": 900,
            "num_ctx": num_ctx,
        },
        **think_field(),
    }
    response = requests.post(
        f"{get_ollama_url()}/api/generate",
        json=payload,
        timeout=MEMO_TIMEOUT_SECS,
    )
    response.raise_for_status()
    body = response.json()
    # A memo built from half a sheet reads exactly like a memo built from all
    # of it, so this must fail loudly rather than persist a partial summary.
    assert_prompt_fit(body, num_ctx, "memo_engine.generate_memo")
    return _normalize_memo(_extract_json(body.get("response", "")))


def _store_memo(conn: sqlite3.Connection, fingerprint: dict, memo: dict) -> None:
    """Persist a single sheet memo."""
    conn.execute(
        """
        INSERT OR REPLACE INTO sheet_memos (
            file_path, file_name, sheet_name, sheet_type, key_figures, anomalies,
            cross_sheet_refs, narrative, analyst_notes, model_used, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            fingerprint.get("file_path", ""),
            fingerprint.get("file_name", ""),
            fingerprint.get("sheet_name", ""),
            memo.get("sheet_type", "unknown"),
            json.dumps(memo.get("key_figures", []), ensure_ascii=False),
            json.dumps(memo.get("anomalies", []), ensure_ascii=False),
            json.dumps(memo.get("cross_sheet_refs", []), ensure_ascii=False),
            memo.get("narrative", ""),
            memo.get("analyst_notes", ""),
            memo.get("model_used", get_reasoning_model()),
            datetime.utcnow().isoformat(timespec="seconds"),
        ),
    )
    conn.commit()


def _memo_row_to_dict(row: sqlite3.Row) -> dict:
    """Convert a SQLite memo row to a dict."""
    return {
        "file_path": row["file_path"],
        "file_name": row["file_name"],
        "sheet_name": row["sheet_name"],
        "sheet_type": row["sheet_type"],
        "key_figures": json.loads(row["key_figures"]),
        "anomalies": json.loads(row["anomalies"]),
        "cross_sheet_refs": json.loads(row["cross_sheet_refs"]),
        "narrative": row["narrative"],
        "analyst_notes": row["analyst_notes"],
        "model_used": row["model_used"],
        "created_at": row["created_at"],
    }


def delete_memos_for_file(file_reference: str, db_path: str | None = None) -> None:
    """Delete all memos for a file path or file name."""
    conn = get_db_connection(db_path)
    ensure_memo_table(conn)
    try:
        if _looks_like_path(file_reference):
            file_path = str(Path(file_reference).expanduser().resolve())
            conn.execute("DELETE FROM sheet_memos WHERE file_path = ?", (file_path,))
        else:
            conn.execute("DELETE FROM sheet_memos WHERE file_name = ?", (file_reference,))
        conn.commit()
    finally:
        conn.close()


def load_memo(file_reference: str, sheet_name: str, db_path: str | None = None) -> Optional[dict]:
    """Load a single memo for a file and sheet."""
    conn = get_db_connection(db_path)
    ensure_memo_table(conn)
    try:
        if _looks_like_path(file_reference):
            file_path = str(Path(file_reference).expanduser().resolve())
            row = conn.execute(
                "SELECT * FROM sheet_memos WHERE file_path = ? AND sheet_name = ?",
                (file_path, sheet_name),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM sheet_memos WHERE file_name = ? AND sheet_name = ?",
                (file_reference, sheet_name),
            ).fetchone()
        return _memo_row_to_dict(row) if row else None
    finally:
        conn.close()


def load_all_memos(file_reference: str, db_path: str | None = None) -> list[dict]:
    """Load all memos for a file path or file name."""
    conn = get_db_connection(db_path)
    ensure_memo_table(conn)
    try:
        if _looks_like_path(file_reference):
            file_path = str(Path(file_reference).expanduser().resolve())
            cursor = conn.execute(
                "SELECT * FROM sheet_memos WHERE file_path = ? ORDER BY sheet_name",
                (file_path,),
            )
        else:
            cursor = conn.execute(
                "SELECT * FROM sheet_memos WHERE file_name = ? ORDER BY sheet_name",
                (file_reference,),
            )
        return [_memo_row_to_dict(row) for row in cursor.fetchall()]
    finally:
        conn.close()


def generate_memos_for_file(
    file_reference: str,
    db_path: str | None = None,
    force: bool = False,
    progress_callback: Optional[Callable[[str, str], None]] = None,
) -> dict:
    """
    Generate memos for all sheets of a file.

    Returns a summary dict with counts and per-sheet outcomes.
    """
    conn = get_db_connection(db_path)
    ensure_memo_table(conn)
    try:
        fingerprints = load_schema_fingerprint(conn, file_reference)
        if not fingerprints:
            return {
                "generated": 0,
                "skipped": 0,
                "errors": 1,
                "details": {},
                "error": f"Kein Schema gefunden fuer {file_reference}",
            }

        details: dict[str, dict] = {}
        generated = 0
        fallbacks = 0
        skipped = 0
        errors = 0

        if force:
            delete_memos_for_file(file_reference, db_path=db_path)

        for fingerprint in fingerprints:
            sheet_name = fingerprint.get("sheet_name", "")
            if progress_callback:
                progress_callback(sheet_name, "memo_start")

            existing = None if force else load_memo(file_reference, sheet_name, db_path=db_path)
            if existing:
                skipped += 1
                details[sheet_name] = {"status": "existing"}
                if progress_callback:
                    progress_callback(sheet_name, "memo_existing")
                continue

            boilerplate, reason = _is_boilerplate_sheet(fingerprint)
            if boilerplate:
                skipped += 1
                details[sheet_name] = {"status": "skipped", "reason": reason}
                if progress_callback:
                    progress_callback(sheet_name, "memo_skipped")
                continue

            try:
                memo = _call_memo_model(_build_sheet_snapshot(conn, fingerprint))
                memo["model_used"] = get_reasoning_model()
                _store_memo(conn, fingerprint, memo)
                details[sheet_name] = {"status": "generated", "memo": memo}
                generated += 1
                if progress_callback:
                    progress_callback(sheet_name, "memo_done")
            except Exception as exc:
                logger.warning("Memo-Generierung fehlgeschlagen fuer '%s': %s", sheet_name, exc)
                try:
                    memo = _build_fallback_memo(conn, fingerprint, str(exc))
                    memo["model_used"] = "deterministic_fallback"
                    _store_memo(conn, fingerprint, memo)
                    details[sheet_name] = {
                        "status": "fallback",
                        "error": str(exc),
                        "memo": memo,
                    }
                    generated += 1
                    fallbacks += 1
                    if progress_callback:
                        progress_callback(sheet_name, "memo_fallback")
                except Exception as fallback_exc:
                    details[sheet_name] = {
                        "status": "error",
                        "error": f"{exc} | fallback: {fallback_exc}",
                    }
                    errors += 1
                    if progress_callback:
                        progress_callback(sheet_name, "memo_error")

        return {
            "generated": generated,
            "fallbacks": fallbacks,
            "skipped": skipped,
            "errors": errors,
            "details": details,
            "error": None,
        }
    finally:
        conn.close()
