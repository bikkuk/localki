from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

logger = logging.getLogger("entity_extractor")

CREATE_SHEET_ENTITIES_SQL = """
CREATE TABLE IF NOT EXISTS sheet_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    file_name TEXT NOT NULL,
    sheet_name TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_value TEXT NOT NULL,
    normalized_value TEXT DEFAULT '',
    numeric_value REAL,
    row_index INTEGER,
    column_name TEXT DEFAULT '',
    is_validated INTEGER DEFAULT 0,
    validation_delta REAL,
    context_text TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE(file_path, sheet_name, entity_type, normalized_value, row_index, column_name)
)
"""

CREATE_FILE_INDEX_SQL = """
CREATE TABLE IF NOT EXISTS file_index (
    file_path TEXT PRIMARY KEY,
    file_name TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    sheet_count INTEGER DEFAULT 0,
    entity_count INTEGER DEFAULT 0,
    company_name TEXT DEFAULT '',
    fiscal_year TEXT DEFAULT '',
    period TEXT DEFAULT '',
    has_validated_figures INTEGER DEFAULT 0,
    last_ingested_at TEXT NOT NULL DEFAULT ''
)
"""

TOTAL_LABEL_RE = re.compile(r"\b(gesamt|total|summe|grand\s*total)\b", re.IGNORECASE)
COMPANY_RE = re.compile(
    r"\b([A-Z][A-Za-z&.,()\- ]{1,80}?\s(?:GmbH|A\.?G\.?|KG|OHG|UG|SE|Ltd\.?|Inc\.?|SARL|LLC))\b"
)
FISCAL_YEAR_RE = re.compile(r"\b(?:FY\s*)?(20\d{2})(?:\s*/\s*(20\d{2}))?\b", re.IGNORECASE)
PERIOD_RE = re.compile(
    r"\b(?:Q[1-4]|[1-4]\.?\s*Quartal|Quartal\s*[1-4]|H[12]|Halbjahr\s*[12]|"
    r"Jan(?:uar)?|Feb(?:ruar)?|Maerz|März|Apr(?:il)?|Mai|Jun[i]?|Jul[i]?|Aug(?:ust)?|"
    r"Sep(?:t(?:ember)?)?|Okt(?:ober)?|Nov(?:ember)?|Dez(?:ember)?)\b",
    re.IGNORECASE,
)
CURRENCY_HINT_RE = re.compile(r"(?:eur|€|usd|gbp|chf)\b", re.IGNORECASE)
TAX_HINT_RE = re.compile(
    r"\b(?:tax|steuer|ust|vat|cit|dt|ptr|ertragsteuer|koerperschaftsteuer|gewerbesteuer)\b",
    re.IGNORECASE,
)
NUMBER_CLEAN_RE = re.compile(r"[^0-9,.\-+]")
GENERIC_SHEET_NAME_RE = re.compile(
    r"^(?:summary|review|contents|title|data|diagnostics|setup|input|questionnaire|issues|temp(?:\s+\w+)?)$",
    re.IGNORECASE,
)
GENERIC_COMPANY_TOKEN_RE = re.compile(
    r"^(?:titel|title|summary|review|contents|data|diagnostics|setup|input|questionnaire|issues|"
    r"temp|tabelle\d*|sheet\d*|kurzanleitung|einfach|kalkulation|einfach-kalkulation|"
    r"umsatplanung|artikel|menge|einzelkosten|gesamtkosten|leistung|bezeichnung|pos|"
    r"gesamt|summe|subtotal|total|euro|eur|usd|gbp|chf|std-v|wdl-v|anteil|prozentsatz)$",
    re.IGNORECASE,
)
COMPANY_SUFFIX_RE = re.compile(r"\b(?:GmbH|A\.?G\.?|KG|OHG|UG|SE|Ltd\.?|Inc\.?|SARL|LLC)\b")


def ensure_entity_tables(conn: sqlite3.Connection) -> None:
    """Ensure entity and file-index tables exist."""
    conn.execute(CREATE_SHEET_ENTITIES_SQL)
    conn.execute(CREATE_FILE_INDEX_SQL)
    conn.commit()


def compute_file_hash(file_path: str) -> str:
    """Return a stable SHA-256 hash for a workbook."""
    hasher = hashlib.sha256()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _normalize_text(value: Any) -> str:
    text = str(value or "").strip()
    return re.sub(r"\s+", " ", text)


def _normalize_file_path(file_reference: str) -> str:
    """Normalize workbook paths so Windows slash variants resolve consistently."""
    try:
        return str(Path(file_reference).expanduser().resolve())
    except Exception:
        return str(file_reference)


def _normalize_key(value: str) -> str:
    return _normalize_text(value).casefold()


def _coerce_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = _normalize_text(value)
    if not text:
        return None
    if re.search(r"[A-Za-z]", text) and not CURRENCY_HINT_RE.search(text):
        return None

    cleaned = NUMBER_CLEAN_RE.sub("", text)
    if not cleaned or cleaned in {"-", "+", ".", ","}:
        return None

    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(".", "").replace(",", ".")

    try:
        return float(cleaned)
    except ValueError:
        return None


def _string_candidates(df: pd.DataFrame, headers: list[str], max_rows: int = 12) -> list[str]:
    values: list[str] = []
    values.extend(str(header) for header in headers if str(header).strip())
    preview = df.head(max_rows).fillna("")
    for _, row in preview.iterrows():
        for value in row.tolist():
            text = _normalize_text(value)
            if text:
                values.append(text)
    return values


def _extract_company_name(df: pd.DataFrame, headers: list[str], file_name: str, sheet_name: str) -> str | None:
    candidates = []
    for text in _string_candidates(df, headers):
        for match in COMPANY_RE.findall(text):
            candidates.append(_normalize_text(match))

    if candidates:
        return Counter(candidates).most_common(1)[0][0]

    fallback = []
    fallback_sources = []
    file_stem = Path(file_name).stem
    if COMPANY_SUFFIX_RE.search(file_stem):
        fallback_sources.append(file_stem)
    if sheet_name and not GENERIC_SHEET_NAME_RE.match(sheet_name.strip()):
        fallback_sources.append(sheet_name)
    fallback_sources.extend(_string_candidates(df, headers, max_rows=5))

    for text in fallback_sources:
        normalized = _normalize_text(text)
        if len(normalized) > 80 or re.search(r"\d", normalized) or normalized.count(" ") > 5:
            continue
        if CURRENCY_HINT_RE.search(normalized):
            continue
        if not COMPANY_SUFFIX_RE.search(normalized):
            continue
        tokens = [token for token in re.split(r"\s+", normalized) if token]
        if any(GENERIC_COMPANY_TOKEN_RE.match(token) for token in tokens):
            continue
        fallback.append(normalized)
    return Counter(fallback).most_common(1)[0][0] if fallback else None


def _choose_best_entity_value(rows: list[sqlite3.Row], entity_type: str) -> str:
    """Pick the most plausible value for one entity type from sheet_entities rows."""
    values: list[str] = []
    for row in rows:
        row_entity_type = row["entity_type"] if isinstance(row, sqlite3.Row) else row[1]
        row_entity_value = row["entity_value"] if isinstance(row, sqlite3.Row) else row[2]
        if row_entity_type != entity_type:
            continue
        value = _normalize_text(row_entity_value)
        if not value:
            continue
        if entity_type == "COMPANY_NAME":
            if CURRENCY_HINT_RE.search(value):
                continue
            tokens = [token for token in re.split(r"\s+", value) if token]
            if len(tokens) < 2 and not COMPANY_SUFFIX_RE.search(value):
                continue
            if any(GENERIC_COMPANY_TOKEN_RE.match(token) for token in tokens):
                continue
        values.append(value)
    return Counter(values).most_common(1)[0][0] if values else ""


def _extract_years_and_periods(texts: Iterable[str]) -> tuple[list[str], list[str]]:
    years: list[str] = []
    periods: list[str] = []
    for text in texts:
        for match in FISCAL_YEAR_RE.finditer(text):
            years.append(match.group(1))
            if match.group(2):
                years.append(match.group(2))
        for match in PERIOD_RE.finditer(text):
            periods.append(_normalize_text(match.group(0)))
    top_years = [item for item, _ in Counter(years).most_common(3)]
    top_periods = [item for item, _ in Counter(periods).most_common(3)]
    return top_years, top_periods


def _row_context(row: pd.Series, max_items: int = 4) -> str:
    parts = []
    for key, value in row.items():
        text = _normalize_text(value)
        if text:
            parts.append(f"{key}: {text}")
        if len(parts) >= max_items:
            break
    return " | ".join(parts)


def _collect_numeric_entities(df: pd.DataFrame, headers: list[str]) -> tuple[list[dict], list[dict]]:
    entities: list[dict] = []
    validated_rows: list[dict] = []
    numeric_cache: list[dict[str, float]] = []

    for _, row in df.iterrows():
        row_numeric: dict[str, float] = {}
        for column_name in headers:
            number = _coerce_number(row.get(column_name))
            if number is not None:
                row_numeric[column_name] = number
        numeric_cache.append(row_numeric)

    last_total_row = -1
    for row_idx, row in df.iterrows():
        row_context = _row_context(row)
        row_numeric = numeric_cache[row_idx]
        row_text_cells = [
            _normalize_text(row.get(column_name))
            for column_name in headers
            if _coerce_number(row.get(column_name)) is None and _normalize_text(row.get(column_name))
        ]
        total_row = any(TOTAL_LABEL_RE.search(text) for text in row_text_cells)

        for column_name, number in row_numeric.items():
            header_text = f"{column_name} {' '.join(row_text_cells)}"
            if TAX_HINT_RE.search(header_text):
                entities.append({
                    "entity_type": "TAX_AMOUNT",
                    "entity_value": f"{number}",
                    "normalized_value": f"{number:.6f}",
                    "numeric_value": number,
                    "row_index": int(row_idx) + 1,
                    "column_name": column_name,
                    "is_validated": 0,
                    "validation_delta": None,
                    "context_text": row_context,
                })
            if CURRENCY_HINT_RE.search(header_text) or total_row:
                entities.append({
                    "entity_type": "CURRENCY_TOTAL",
                    "entity_value": f"{number}",
                    "normalized_value": f"{number:.6f}",
                    "numeric_value": number,
                    "row_index": int(row_idx) + 1,
                    "column_name": column_name,
                    "is_validated": 0,
                    "validation_delta": None,
                    "context_text": row_context,
                })

        if not total_row:
            continue

        for column_name, total_value in row_numeric.items():
            running_sum = 0.0
            contributing_rows = 0
            scan_idx = row_idx - 1
            while scan_idx > last_total_row:
                previous_row_texts = [
                    _normalize_text(df.iloc[scan_idx].get(header))
                    for header in headers
                    if _coerce_number(df.iloc[scan_idx].get(header)) is None and _normalize_text(df.iloc[scan_idx].get(header))
                ]
                if any(TOTAL_LABEL_RE.search(text) for text in previous_row_texts):
                    break
                previous_number = numeric_cache[scan_idx].get(column_name)
                if previous_number is not None:
                    running_sum += previous_number
                    contributing_rows += 1
                scan_idx -= 1

            if contributing_rows == 0:
                continue
            if abs(total_value) < 1e-9:
                delta = abs(running_sum - total_value)
                is_validated = delta < 0.01
            else:
                delta = abs(running_sum - total_value) / abs(total_value)
                is_validated = delta < 0.01
            if is_validated:
                validated_rows.append({
                    "entity_type": "VALIDATED_FIGURE",
                    "entity_value": f"{total_value}",
                    "normalized_value": f"{total_value:.6f}",
                    "numeric_value": total_value,
                    "row_index": int(row_idx) + 1,
                    "column_name": column_name,
                    "is_validated": 1,
                    "validation_delta": float(delta),
                    "context_text": row_context,
                })
        last_total_row = row_idx

    entities.extend(validated_rows)
    return entities, validated_rows


def extract_sheet_entities(
    file_path: str,
    file_name: str,
    sheet_name: str,
    df: pd.DataFrame,
    headers: list[str],
) -> tuple[list[dict], dict]:
    """Extract sheet-level entities and light validation metadata."""
    entities: list[dict] = []
    candidate_texts = _string_candidates(df, headers)
    company_name = _extract_company_name(df, headers, file_name, sheet_name)
    if company_name:
        entities.append({
            "entity_type": "COMPANY_NAME",
            "entity_value": company_name,
            "normalized_value": _normalize_key(company_name),
            "numeric_value": None,
            "row_index": None,
            "column_name": "",
            "is_validated": 0,
            "validation_delta": None,
            "context_text": f"Datei: {file_name} | Blatt: {sheet_name}",
        })

    years, periods = _extract_years_and_periods(candidate_texts + [file_name, sheet_name])
    for year in years[:3]:
        entities.append({
            "entity_type": "FISCAL_YEAR",
            "entity_value": year,
            "normalized_value": year,
            "numeric_value": float(year),
            "row_index": None,
            "column_name": "",
            "is_validated": 0,
            "validation_delta": None,
            "context_text": f"Datei: {file_name} | Blatt: {sheet_name}",
        })
    for period in periods[:4]:
        entities.append({
            "entity_type": "PERIOD",
            "entity_value": period,
            "normalized_value": _normalize_key(period),
            "numeric_value": None,
            "row_index": None,
            "column_name": "",
            "is_validated": 0,
            "validation_delta": None,
            "context_text": f"Datei: {file_name} | Blatt: {sheet_name}",
        })

    numeric_entities, validated_rows = _collect_numeric_entities(df, headers)
    entities.extend(numeric_entities)

    deduped: list[dict] = []
    seen = set()
    for entity in entities:
        dedupe_key = (
            entity["entity_type"],
            entity.get("normalized_value") or "",
            entity.get("row_index"),
            entity.get("column_name") or "",
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        deduped.append(entity)

    metadata = {
        "company_name": company_name or "",
        "fiscal_year": years[0] if years else "",
        "period": periods[0] if periods else "",
        "has_validated_figures": bool(validated_rows),
        "entity_count": len(deduped),
    }
    return deduped, metadata


def replace_sheet_entities(
    conn: sqlite3.Connection,
    file_path: str,
    file_name: str,
    sheet_name: str,
    entities: list[dict],
) -> None:
    """Replace entity rows for a single sheet."""
    ensure_entity_tables(conn)
    normalized_file_path = _normalize_file_path(file_path)
    conn.execute(
        "DELETE FROM sheet_entities WHERE file_path = ? AND sheet_name = ?",
        (normalized_file_path, sheet_name),
    )
    now = datetime.utcnow().isoformat(timespec="seconds")
    conn.executemany(
        """
        INSERT OR REPLACE INTO sheet_entities (
            file_path, file_name, sheet_name, entity_type, entity_value, normalized_value,
            numeric_value, row_index, column_name, is_validated, validation_delta,
            context_text, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                normalized_file_path,
                file_name,
                sheet_name,
                entity["entity_type"],
                str(entity.get("entity_value", "")),
                str(entity.get("normalized_value", "")),
                entity.get("numeric_value"),
                entity.get("row_index"),
                str(entity.get("column_name", "")),
                int(bool(entity.get("is_validated"))),
                entity.get("validation_delta"),
                str(entity.get("context_text", "")),
                now,
            )
            for entity in entities
        ],
    )
    conn.commit()


def update_file_index(
    conn: sqlite3.Connection,
    file_path: str,
    file_name: str,
    file_hash: str,
) -> None:
    """Aggregate file-level entity metadata."""
    ensure_entity_tables(conn)
    normalized_file_path = _normalize_file_path(file_path)
    rows = conn.execute(
        """
        SELECT
            sheet_name, entity_type, entity_value, is_validated
        FROM sheet_entities
        WHERE file_path = ?
        """,
        (normalized_file_path,),
    ).fetchall()
    sheet_count = len({(row["sheet_name"] if isinstance(row, sqlite3.Row) else row[0]) for row in rows})
    entity_count = len(rows)
    company_name = _choose_best_entity_value(rows, "COMPANY_NAME")
    fiscal_year = _choose_best_entity_value(rows, "FISCAL_YEAR")
    period = _choose_best_entity_value(rows, "PERIOD")
    has_validated_figures = int(
        any(
            ((row["entity_type"] if isinstance(row, sqlite3.Row) else row[1]) == "VALIDATED_FIGURE")
            and bool(row["is_validated"] if isinstance(row, sqlite3.Row) else row[3])
            for row in rows
        )
    )
    now = datetime.utcnow().isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO file_index (
            file_path, file_name, file_hash, sheet_count, entity_count,
            company_name, fiscal_year, period, has_validated_figures, last_ingested_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(file_path) DO UPDATE SET
            file_name = excluded.file_name,
            file_hash = excluded.file_hash,
            sheet_count = excluded.sheet_count,
            entity_count = excluded.entity_count,
            company_name = excluded.company_name,
            fiscal_year = excluded.fiscal_year,
            period = excluded.period,
            has_validated_figures = excluded.has_validated_figures,
            last_ingested_at = excluded.last_ingested_at
        """,
        (
            normalized_file_path,
            file_name,
            file_hash,
            sheet_count,
            entity_count,
            company_name,
            fiscal_year,
            period,
            has_validated_figures,
            now,
        ),
    )
    conn.commit()


def get_file_index_entry(conn: sqlite3.Connection, file_reference: str) -> dict | None:
    """Return one file-index row by path or unique basename."""
    ensure_entity_tables(conn)
    path = _normalize_file_path(file_reference) if re.search(r"[\\/]", str(file_reference)) else None
    if path:
        row = conn.execute("SELECT * FROM file_index WHERE file_path = ?", (path,)).fetchone()
        if row:
            return dict(row)
    rows = conn.execute("SELECT * FROM file_index WHERE file_name = ?", (Path(file_reference).name,)).fetchall()
    if len(rows) == 1:
        return dict(rows[0])
    return None


def lookup_entities(
    conn: sqlite3.Connection,
    file_reference: str,
    sheet_name: str | None = None,
    entity_types: list[str] | None = None,
    validated_only: bool = False,
    limit: int = 50,
) -> list[dict]:
    """Lookup entity rows for a workbook."""
    ensure_entity_tables(conn)
    clauses = []
    params: list[Any] = []
    if re.search(r"[\\/]", str(file_reference)):
        clauses.append("file_path = ?")
        params.append(_normalize_file_path(file_reference))
    else:
        clauses.append("file_name = ?")
        params.append(Path(file_reference).name)
    if sheet_name:
        clauses.append("sheet_name = ?")
        params.append(sheet_name)
    if entity_types:
        placeholders = ",".join("?" for _ in entity_types)
        clauses.append(f"entity_type IN ({placeholders})")
        params.extend(entity_types)
    if validated_only:
        clauses.append("is_validated = 1")

    where = " AND ".join(clauses) if clauses else "1=1"
    rows = conn.execute(
        f"SELECT * FROM sheet_entities WHERE {where} ORDER BY sheet_name, row_index, column_name LIMIT ?",
        tuple(params + [limit]),
    ).fetchall()
    return [dict(row) for row in rows]


def summarize_entities_for_sheet(
    conn: sqlite3.Connection,
    file_reference: str,
    sheet_name: str,
) -> dict:
    """Return a compact entity summary for one sheet."""
    rows = lookup_entities(conn, file_reference, sheet_name=sheet_name, limit=200)
    summary = {
        "company_name": "",
        "fiscal_year": "",
        "period": "",
        "has_validated_figures": False,
        "entity_count": len(rows),
        "validated_figures": [],
    }
    for row in rows:
        if row["entity_type"] == "COMPANY_NAME" and not summary["company_name"]:
            summary["company_name"] = row["entity_value"]
        elif row["entity_type"] == "FISCAL_YEAR" and not summary["fiscal_year"]:
            summary["fiscal_year"] = row["entity_value"]
        elif row["entity_type"] == "PERIOD" and not summary["period"]:
            summary["period"] = row["entity_value"]
        elif row["entity_type"] == "VALIDATED_FIGURE" and row.get("is_validated"):
            summary["has_validated_figures"] = True
            summary["validated_figures"].append(
                {
                    "row_index": row.get("row_index"),
                    "column_name": row.get("column_name"),
                    "numeric_value": row.get("numeric_value"),
                    "validation_delta": row.get("validation_delta"),
                }
            )
    return summary


def lookup_question_entities(
    conn: sqlite3.Connection,
    file_reference: str,
    question: str,
    limit: int = 20,
) -> list[dict]:
    """Return entity hits ranked against the question text."""
    question_norm = _normalize_key(question)
    tokens = [token for token in re.findall(r"[a-zA-Z0-9äöüÄÖÜß]+", question_norm) if len(token) >= 3]
    rows = lookup_entities(conn, file_reference, limit=200)
    scored = []
    for row in rows:
        hay = " ".join(
            str(row.get(key, "")) for key in ("entity_value", "column_name", "context_text", "sheet_name")
        ).casefold()
        score = sum(1 for token in tokens if token in hay)
        if score:
            scored.append((score + (2 if row.get("is_validated") else 0), row))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in scored[:limit]]
