"""
text_to_sql.py

Convert German workbook questions into safe read-only SQLite queries.
This module stays fully local and supports candidate-sheet retries.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

import numpy as np
from .engine_config import (
    get_engine_db_path,
    TorchRuntimeReadinessError,
    get_embedding_model as get_config_embedding_model,
    get_num_ctx,
    get_ollama_model,
    get_ollama_url,
    get_preferred_torch_device,
    require_local_transformer_runtime,
)
from .entity_extractor import (
    ensure_entity_tables,
    get_file_index_entry,
    lookup_entities,
    lookup_question_entities,
    summarize_entities_for_sheet,
)
from .learning_store import (
    build_template_key,
    ensure_learning_tables,
    extract_trace_values,
    get_label_corrections,
    get_template_mappings,
    promote_successful_fact_rows,
    record_query_trace,
)
from langchain_core.prompts import PromptTemplate
from langchain_community.llms import Ollama

from app.core.ollama_guard import langchain_llm
from .runtime_observability import log_runtime_event
from sentence_transformers import SentenceTransformer

SAMPLE_ROWS = 3
DEFAULT_CANDIDATE_SHEETS = 3
CANONICAL_FACT_TOP_K = 8
EMBEDDING_MODEL = os.getenv("LOCALKI_EMBEDDING_MODEL", "").strip() or get_config_embedding_model()

SHEET_EMBEDDING_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS sheet_rank_embeddings (
    cache_key    TEXT PRIMARY KEY,
    model_name   TEXT NOT NULL,
    file_path    TEXT NOT NULL,
    file_name    TEXT NOT NULL,
    sheet_name   TEXT NOT NULL,
    embedding    TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
"""

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("text_to_sql")


CANONICAL_FACT_TABLE = "workbook_canonical_facts"
QUESTION_STOPWORDS = {
    "was", "wie", "viel", "viele", "ist", "sind", "der", "die", "das", "den", "dem",
    "des", "ein", "eine", "einer", "einem", "einen", "und", "oder", "fuer", "für",
    "mit", "ohne", "im", "in", "am", "an", "auf", "zu", "vom", "von", "pro",
    "denn", "bitte", "zeige", "nenn", "mir", "eine", "einen", "einer",
}
QUESTION_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
QUESTION_QUARTER_RE = re.compile(r"\b(Q[1-4])\b", re.IGNORECASE)


_ollama_clients: dict[tuple[str, str, float, int], Ollama] = {}
_ollama_clients_lock = threading.Lock()


def _get_cached_ollama_client(temperature: float, num_predict: int) -> Ollama:
    """Return a cached Ollama client instance for the current local model."""
    # num_ctx is part of the key: OllamaLLM defaults it to None, which leaves the
    # window up to the server, and a cached client must not outlive a changed
    # setting (app/core/ollama_guard.py).
    key = (get_ollama_url(), get_ollama_model(), float(temperature), int(num_predict),
           get_num_ctx())
    client = _ollama_clients.get(key)
    if client is None:
        with _ollama_clients_lock:
            client = _ollama_clients.get(key)
            if client is None:
                client = langchain_llm(
                    base_url=key[0],
                    model=key[1],
                    temperature=key[2],
                    num_predict=key[3],
                    num_ctx=key[4],
                )
                _ollama_clients[key] = client
                log_runtime_event(
                    "text_to_sql",
                    "ollama_client_init",
                    "ollama_local",
                    {
                        "url": key[0],
                        "model": key[1],
                        "temperature": key[2],
                        "num_predict": key[3],
                        "num_ctx": key[4],
                    },
                    once_key=f"text_to_sql_ollama::{key[0]}::{key[1]}::{key[2]}::{key[3]}::{key[4]}",
                )
    return client


def get_sql_llm() -> Ollama:
    """Return the local Ollama model for SQL generation."""
    return _get_cached_ollama_client(temperature=0.0, num_predict=1024)


def get_answer_llm() -> Ollama:
    """Return the local Ollama model for short German result summaries."""
    return _get_cached_ollama_client(temperature=0.1, num_predict=512)


_embedding_model: Optional[SentenceTransformer] = None
_sheet_embedding_cache: dict[str, np.ndarray] = {}
_embedding_model_lock = threading.Lock()


def _resolve_local_model_reference(model_reference: str, label: str) -> str:
    """Resolve a local model path or cached model identifier for offline-only loading."""
    if not model_reference:
        raise FileNotFoundError(f"Kein lokaler Pfad fuer das {label} konfiguriert.")

    candidate = Path(model_reference).expanduser()
    if candidate.exists():
        return str(candidate.resolve())

    return model_reference


def get_embedding_model() -> SentenceTransformer:
    """Lazy-load the local embedding model for sheet ranking."""
    global _embedding_model
    if _embedding_model is None:
        with _embedding_model_lock:
            if _embedding_model is None:
                model_reference = _resolve_local_model_reference(
                    EMBEDDING_MODEL,
                    "Embedding-Modell fuer Blattauswahl",
                )
                try:
                    runtime_status = require_local_transformer_runtime("sheet_ranking_embeddings")
                except TorchRuntimeReadinessError as exc:
                    log_runtime_event(
                        "text_to_sql",
                        "sheet_ranking_runtime_readiness",
                        str(exc.status.get("status", "not_ready")),
                        exc.status,
                        once_key="text_to_sql_runtime_readiness_failure",
                    )
                    raise
                device = str(runtime_status.get("device") or get_preferred_torch_device())
                logger.info(
                    "Lade lokales Embedding-Modell fuer Blattauswahl auf %s: %s",
                    device,
                    model_reference,
                )
                _embedding_model = SentenceTransformer(
                    model_reference,
                    local_files_only=True,
                    device=device,
                )
                log_runtime_event(
                    "text_to_sql",
                    "sheet_ranking_model_load",
                    "gpu_cuda" if device == "cuda" else "cpu_only",
                    {
                        "model_reference": model_reference,
                        "device": device,
                        "runtime_status": runtime_status,
                    },
                    once_key=f"text_to_sql_embed::{model_reference}::{device}",
                )
    return _embedding_model


def _sheet_embedding_cache_key(fingerprint: dict) -> str:
    """Build a stable cache key for one sheet embedding."""
    payload = {
        "model": EMBEDDING_MODEL,
        "file_path": fingerprint.get("file_path", ""),
        "file_name": fingerprint.get("file_name", ""),
        "sheet_name": fingerprint.get("sheet_name", ""),
        "raw_headers": fingerprint.get("raw_headers", ""),
        "semantic_descriptions": fingerprint.get("semantic_descriptions", ""),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(encoded.encode("utf-8")).hexdigest()


def _sheet_text_for_embedding(fingerprint: dict) -> str:
    """Build the semantic text used for sheet ranking embeddings."""
    semantic = json.loads(fingerprint.get("semantic_descriptions", "{}"))
    headers = json.loads(fingerprint.get("raw_headers", "[]"))
    text_parts = [fingerprint["sheet_name"]]
    text_parts.extend(headers)
    text_parts.extend(semantic.values())
    return " ".join(str(part) for part in text_parts)


def _load_persisted_sheet_embeddings(
    cache_keys: list[str],
    db_path: str | None = None,
) -> dict[str, np.ndarray]:
    """Load previously stored sheet embeddings from SQLite."""
    if not cache_keys:
        return {}

    try:
        conn = get_db_connection(db_path)
    except Exception as exc:
        logger.debug("Persistenter Embedding-Cache nicht verfuegbar: %s", exc)
        return {}

    try:
        placeholders = ",".join("?" for _ in cache_keys)
        rows = conn.execute(
            f"SELECT cache_key, embedding FROM sheet_rank_embeddings WHERE cache_key IN ({placeholders})",
            tuple(cache_keys),
        ).fetchall()
        loaded: dict[str, np.ndarray] = {}
        for row in rows:
            try:
                loaded[row["cache_key"]] = np.asarray(json.loads(row["embedding"]), dtype=np.float32)
            except Exception as exc:
                logger.debug("Persistiertes Embedding konnte nicht gelesen werden: %s", exc)
        return loaded
    finally:
        conn.close()


def _store_persisted_sheet_embeddings(
    entries: list[tuple[dict, str, np.ndarray]],
    db_path: str | None = None,
) -> None:
    """Persist newly computed sheet embeddings for later sessions."""
    if not entries:
        return

    try:
        conn = get_db_connection(db_path)
    except Exception as exc:
        logger.debug("Persistenter Embedding-Cache konnte nicht geoeffnet werden: %s", exc)
        return

    try:
        now = datetime.utcnow().isoformat(timespec="seconds")
        conn.executemany(
            """
            INSERT OR REPLACE INTO sheet_rank_embeddings (
                cache_key, model_name, file_path, file_name, sheet_name, embedding, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    cache_key,
                    EMBEDDING_MODEL,
                    fingerprint.get("file_path", ""),
                    fingerprint.get("file_name", ""),
                    fingerprint.get("sheet_name", ""),
                    json.dumps(embedding.tolist(), ensure_ascii=False),
                    now,
                )
                for fingerprint, cache_key, embedding in entries
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _tokenize_for_match(text: str) -> set[str]:
    """Tokenize text into lowercase words for lexical overlap scoring."""
    return set(re.findall(r"[A-Za-z0-9ÄÖÜäöüß]+", str(text).lower()))


def _expand_query_tokens(question_tokens: set[str]) -> set[str]:
    """Expand German finance vocabulary toward workbook English terminology."""
    expanded = set(question_tokens)
    synonym_map = {
        "gewinn": {"profit", "gain", "income", "earnings", "result"},
        "verlust": {"loss"},
        "steuer": {"tax", "deferred", "current"},
        "summe": {"sum", "total"},
        "gesamt": {"total", "overall"},
        "dokumente": {"document", "workbook", "file"},
        "dokument": {"document", "workbook", "file"},
        "datei": {"file", "workbook"},
        "blatt": {"sheet", "tab"},
        "blaetter": {"sheet", "sheets", "tab", "tabs"},
        "blatter": {"sheet", "sheets", "tab", "tabs"},
        "quartal": {"quarter", "q1", "q2", "q3", "q4"},
        "jahr": {"year"},
    }
    for token in list(question_tokens):
        expanded.update(synonym_map.get(token, set()))
    return expanded


def _expand_german_token_variants(tokens: set[str]) -> set[str]:
    """Expand common German transliterations like ae/oe/ue/ss."""
    expanded = set(tokens)
    for token in list(tokens):
        expanded.add(token.replace("ae", "ä").replace("oe", "ö").replace("ue", "ü").replace("ss", "ß"))
        expanded.add(token.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss"))
    return expanded


def _normalize_match_text(text: str) -> str:
    """Normalize text for matching across German transliterations."""
    normalized = str(text or "").casefold()
    normalized = normalized.replace("ae", "ä").replace("oe", "ö").replace("ue", "ü").replace("ss", "ß")
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _meaningful_query_tokens(question: str) -> set[str]:
    """Return expanded, lower-noise query tokens for deterministic fact matching."""
    tokens = _expand_german_token_variants(_expand_query_tokens(_tokenize_for_match(question)))
    return {
        token
        for token in tokens
        if token and len(token) > 1 and token not in QUESTION_STOPWORDS
    }


def _sheet_role_bias(question_tokens: set[str], sheet_name: str) -> float:
    """Apply a small role-aware bias to sheet ranking."""
    normalized = sheet_name.casefold()
    financial_tokens = {
        "gewinn", "verlust", "tax", "steuer", "income", "profit",
        "deferred", "journal", "ptr", "credit", "nol", "lease",
    }
    if not (question_tokens & financial_tokens):
        return 0.0

    helpful_patterns = ("summary", "journal", "cit", "dt", "ptr", "tax", "nol", "va", "lease", "data", "gain")
    weak_patterns = ("questionnaire", "review", "title", "contents", "chklst", "temp", "support", "setup", "input")

    if any(pattern in normalized for pattern in helpful_patterns):
        return 0.12
    if any(pattern in normalized for pattern in weak_patterns):
        return -0.20
    return 0.0


def _sheet_lexical_score(question_tokens: set[str], fingerprint: dict) -> float:
    """Score a sheet using lexical overlap over name, headers, and semantics."""
    semantic = json.loads(fingerprint.get("semantic_descriptions", "{}"))
    headers = json.loads(fingerprint.get("raw_headers", "[]"))

    candidate_parts = [fingerprint.get("sheet_name", "")]
    candidate_parts.extend(headers)
    candidate_parts.extend(semantic.values())
    candidate_tokens = _tokenize_for_match(" ".join(str(part) for part in candidate_parts))

    if not question_tokens or not candidate_tokens:
        return 0.0

    overlap = len(question_tokens & candidate_tokens) / max(1, len(question_tokens))
    sheet_name_tokens = _tokenize_for_match(fingerprint.get("sheet_name", ""))
    sheet_bonus = 0.25 if question_tokens & sheet_name_tokens else 0.0
    return overlap + sheet_bonus + _sheet_role_bias(question_tokens, fingerprint.get("sheet_name", ""))


def _rank_sheet_candidates_lexical(question: str, fingerprints: list[dict]) -> list[dict]:
    """Rank sheets using lexical overlap only."""
    question_tokens = _expand_query_tokens(_tokenize_for_match(question))
    return sorted(
        (
            {
                "fingerprint": fp,
                "sheet_name": fp["sheet_name"],
                "score": _sheet_lexical_score(question_tokens, fp),
                "method": "lexical",
            }
            for fp in fingerprints
        ),
        key=lambda item: item["score"],
        reverse=True,
    )


def get_db_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Return a row-factory-enabled SQLite connection."""
    path = str(db_path or get_engine_db_path())
    if not Path(path).exists():
        raise FileNotFoundError(f"Datenbank nicht gefunden: {path}")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute(SHEET_EMBEDDING_CACHE_DDL)
    ensure_entity_tables(conn)
    ensure_learning_tables(conn)
    conn.commit()
    return conn


def _template_key_for_fingerprint(fingerprint: dict) -> str:
    """Build the reusable template key for one sheet fingerprint."""
    raw_headers = fingerprint.get("raw_headers", "[]")
    try:
        headers = json.loads(raw_headers) if isinstance(raw_headers, str) else list(raw_headers or [])
    except Exception:
        headers = []
    return build_template_key(fingerprint.get("sheet_name", ""), headers)


def _build_canonical_fact_label(row: dict) -> str:
    """Compose a reusable canonical label from the available fact context."""
    parts: list[str] = []
    for value in (
        row.get("label_normalized", "") or row.get("label_text", ""),
        row.get("header_text", ""),
        row.get("section_title", ""),
        row.get("period_text", ""),
        row.get("period_key", ""),
        row.get("period_grain", ""),
        row.get("quarter_hint", ""),
        row.get("year_hint", ""),
    ):
        normalized = _normalize_match_text(value)
        if not normalized or normalized in parts:
            continue
        parts.append(normalized)
    return " | ".join(parts[:6])


def _apply_learning_to_canonical_rows(
    conn: sqlite3.Connection,
    file_path: str,
    fingerprints: list[dict],
    rows: list[dict],
) -> list[dict]:
    """Enrich canonical fact rows with exact-workbook and template mappings."""
    exact_maps_by_sheet = {
        fp["sheet_name"]: get_label_corrections(
            conn,
            file_scope=file_path,
            sheet_name=fp["sheet_name"],
        )
        for fp in fingerprints
    }
    template_label_maps_by_sheet = {
        fp["sheet_name"]: get_template_mappings(
            conn,
            template_key=_template_key_for_fingerprint(fp),
            mapping_kind="label_to_canonical",
        )
        for fp in fingerprints
    }
    template_signature_maps_by_sheet = {
        fp["sheet_name"]: get_template_mappings(
            conn,
            template_key=_template_key_for_fingerprint(fp),
            mapping_kind="fact_signature",
        )
        for fp in fingerprints
    }

    enriched_rows: list[dict] = []
    for original_row in rows:
        row = dict(original_row)
        sheet_name = row.get("sheet_name", "")
        label_key = _normalize_match_text(row.get("label_text", ""))
        header_key = _normalize_match_text(row.get("header_text", ""))
        persisted_canonical = str(row.get("canonical_label", "") or "").strip()
        signature_key = f"{label_key} || {header_key}" if label_key and header_key else ""
        base_canonical = _build_canonical_fact_label(row)
        learned_canonical = ""
        if signature_key:
            learned_canonical = template_signature_maps_by_sheet.get(sheet_name, {}).get(signature_key, "")
        if not learned_canonical and label_key and not header_key:
            learned_canonical = exact_maps_by_sheet.get(sheet_name, {}).get(label_key, "")
        if not learned_canonical and label_key and not header_key:
            learned_canonical = template_label_maps_by_sheet.get(sheet_name, {}).get(label_key, "")

        row["label_normalized"] = row.get("label_normalized", "") or _normalize_match_text(row.get("label_text", ""))
        row["canonical_label_base"] = base_canonical
        row["canonical_label"] = persisted_canonical or (
            base_canonical if header_key else (learned_canonical or base_canonical)
        )
        enriched_rows.append(row)

    return enriched_rows


def _record_query_trace_safe(
    conn: sqlite3.Connection,
    *,
    file_path: str,
    file_name: str,
    question: str,
    source_mode: str,
    selected_sheet: str,
    result_count: int,
    sql_preview: str,
    rows: list[dict],
) -> None:
    """Persist a best-effort local trace without affecting the query result."""
    try:
        trace_rows = rows
        if any(str(row.get("total_kind", "")) == "explicit_total" for row in rows):
            trace_rows = [
                row for row in rows
                if str(row.get("total_kind", "")) != "heuristic_total"
            ]
        matched_cells, matched_labels = extract_trace_values(trace_rows)
        record_query_trace(
            conn,
            file_path=file_path,
            file_name=file_name,
            question=question,
            source_mode=source_mode,
            selected_sheet=selected_sheet,
            result_count=len(trace_rows),
            sql_preview=sql_preview,
            matched_cells=matched_cells,
            matched_labels=matched_labels,
        )
    except Exception as exc:
        logger.warning("Lokale Lernspur konnte nicht gespeichert werden: %s", exc)


def _promote_query_learning_safe(
    conn: sqlite3.Connection,
    *,
    file_path: str,
    selected_sheet: str,
    fingerprints: list[dict],
    rows: list[dict],
) -> None:
    """Promote successful deterministic fact hits into reusable local mappings."""
    try:
        learning_rows = rows
        if any(str(row.get("total_kind", "")) == "explicit_total" for row in rows):
            learning_rows = [
                row for row in rows
                if str(row.get("total_kind", "")) != "heuristic_total"
            ]
        if not selected_sheet or not learning_rows:
            return
        if not any(str(row.get("label_text", "") or "").strip() for row in learning_rows):
            return
        fingerprint = next((fp for fp in fingerprints if fp.get("sheet_name") == selected_sheet), None)
        if not fingerprint:
            return
        promote_successful_fact_rows(
            conn,
            file_scope=file_path,
            sheet_name=selected_sheet,
            template_key=_template_key_for_fingerprint(fingerprint),
            rows=learning_rows,
        )
    except Exception as exc:
        logger.warning("Lokale Template-Lernspur konnte nicht aktualisiert werden: %s", exc)


def _looks_like_path(file_reference: str) -> bool:
    """Return True when a file reference looks like a filesystem path."""
    return bool(re.search(r"[\\/]", file_reference)) or Path(file_reference).is_absolute()


def _fetch_fingerprints(
    conn: sqlite3.Connection,
    column_name: str,
    value: str,
    sheet_name: str | None = None,
) -> list[dict]:
    """Fetch schema fingerprint rows via a whitelisted column."""
    if column_name not in {"file_path", "file_name"}:
        raise ValueError(f"Nicht unterstuetzte Suchspalte: {column_name}")

    if sheet_name:
        cursor = conn.execute(
            f"SELECT * FROM schema_fingerprints WHERE {column_name} = ? AND sheet_name = ? ORDER BY id",
            (value, sheet_name),
        )
    else:
        cursor = conn.execute(
            f"SELECT * FROM schema_fingerprints WHERE {column_name} = ? ORDER BY id",
            (value,),
        )
    return [dict(row) for row in cursor.fetchall()]


def load_schema_fingerprint(
    conn: sqlite3.Connection,
    file_reference: str,
    sheet_name: str | None = None,
) -> list[dict]:
    """Load schema fingerprints for a file path or unique file name."""
    if _looks_like_path(file_reference):
        resolved_path = str(Path(file_reference).expanduser().resolve())
        rows = _fetch_fingerprints(conn, "file_path", resolved_path, sheet_name)
        if rows:
            return rows
        if resolved_path != file_reference:
            return _fetch_fingerprints(conn, "file_path", file_reference, sheet_name)
        return []

    rows = _fetch_fingerprints(conn, "file_name", file_reference, sheet_name)
    distinct_paths = {row["file_path"] for row in rows}
    if len(distinct_paths) > 1:
        raise ValueError(
            f"Mehrere importierte Dateien heissen '{file_reference}'. "
            "Bitte verwenden Sie den vollstaendigen Dateipfad."
        )
    return rows


def _load_incomplete_sheets(conn: sqlite3.Connection, file_reference: str) -> dict[str, str]:
    """Return ``{sheet_name: reason_de}`` for INCOMPLETE ingest states (trust repair 2.1)."""
    if _looks_like_path(file_reference):
        column = "file_path"
        values = {str(Path(file_reference).expanduser().resolve()), str(file_reference)}
    else:
        column = "file_name"
        values = {str(file_reference)}
    incomplete: dict[str, str] = {}
    for value in values:
        try:
            rows = conn.execute(
                f"SELECT sheet_name, reason_de FROM sheet_ingest_status "
                f"WHERE status = 'INCOMPLETE' AND {column} = ?",
                (value,),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}
        for row in rows:
            incomplete[str(row[0])] = str(row[1] or "")
    return incomplete


def load_sheet_formula_status(
    file_reference: str,
    sheet_name: str,
    db_path: str | None = None,
) -> tuple[str, str]:
    """Return the persisted formula capture state for a sheet (trust repair 2.4).

    Returns ``(status, reason_de)`` with status ``COMPLETE | PARTIAL |
    NOT_LOADED``. When nothing is persisted (ingest predates 2.4, unknown
    sheet, old DB) the state is unknown and reported as ``NOT_LOADED`` with a
    re-import hint - never assumed complete.
    """
    if _looks_like_path(file_reference):
        column = "file_path"
        values = {str(Path(file_reference).expanduser().resolve()), str(file_reference)}
    else:
        column = "file_name"
        values = {str(file_reference)}
    try:
        conn = get_db_connection(db_path)
    except (FileNotFoundError, sqlite3.Error):
        conn = None
    if conn is not None:
        try:
            for value in values:
                try:
                    row = conn.execute(
                        f"SELECT status, reason_de FROM sheet_formula_status "
                        f"WHERE {column} = ? AND sheet_name = ?",
                        (value, sheet_name),
                    ).fetchone()
                except sqlite3.OperationalError:
                    row = None
                if row is not None:
                    return str(row[0] or "NOT_LOADED"), str(row[1] or "")
        finally:
            conn.close()
    return (
        "NOT_LOADED",
        "Formelstatus nicht erfasst (Import vor Reparatur 2.4). "
        "Datei erneut importieren, um Formeln vollstaendig zu erfassen.",
    )


def _select_incomplete_refusal_sheet(
    question: str,
    requested_sheet: str | None,
    incomplete_sheets: dict[str, str],
    has_fingerprints: bool,
) -> str | None:
    """Pick the INCOMPLETE sheet a query touches, or ``None`` if it touches none.

    A query touches an incomplete sheet when it requests it explicitly, when
    the question names it, or when nothing else is ingested for the file.
    """
    if not incomplete_sheets:
        return None
    if requested_sheet is not None and requested_sheet in incomplete_sheets:
        return requested_sheet
    if not has_fingerprints:
        return sorted(incomplete_sheets)[0]
    normalized_question = _normalize_match_text(question)
    for sheet_name in sorted(incomplete_sheets):
        normalized_name = _normalize_match_text(sheet_name)
        if normalized_name and normalized_name in normalized_question:
            return sheet_name
    return None


def _apply_incomplete_refusal(result: dict, sheet_name: str, reason_de: str, file_label: str) -> dict:
    """Refuse a query touching an INCOMPLETE sheet — never a partial answer."""
    detail = f" Grund: {reason_de}" if reason_de else ""
    answer = (
        f"Das Blatt '{sheet_name}' der Datei '{file_label}' ist unvollstaendig "
        f"eingelesen (INCOMPLETE). Um Teilergebnisse zu vermeiden, wird diese "
        f"Frage nicht beantwortet.{detail}"
    )
    result["success"] = False
    result["sql_generated"] = None
    result["result_rows"] = []
    result["result_count"] = 0
    result["answer_german"] = answer
    result["refusal_answer_german"] = answer
    result["error"] = (
        f"Blatt '{sheet_name}' unvollstaendig eingelesen (Zeilenlimit) - Abfrage abgelehnt."
    )
    logger.warning(result["error"])
    return result


def get_sample_rows(conn: sqlite3.Connection, table_name: str, n: int = SAMPLE_ROWS) -> list[dict]:
    """Fetch first N rows from a data table."""
    try:
        cursor = conn.execute(f'SELECT * FROM "{table_name}" LIMIT ?', (n,))
        columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows]
    except sqlite3.OperationalError as exc:
        logger.warning("Konnte Beispielzeilen nicht laden aus '%s': %s", table_name, exc)
        return []


def get_file_index_summary(conn: sqlite3.Connection, file_reference: str) -> dict:
    """Return file-level entity metadata for a workbook when available."""
    entry = get_file_index_entry(conn, file_reference) or {}
    return {
        "file_path": entry.get("file_path", ""),
        "file_name": entry.get("file_name", Path(file_reference).name),
        "file_hash": entry.get("file_hash", ""),
        "sheet_count": int(entry.get("sheet_count", 0) or 0),
        "entity_count": int(entry.get("entity_count", 0) or 0),
        "company_name": entry.get("company_name", ""),
        "fiscal_year": entry.get("fiscal_year", ""),
        "period": entry.get("period", ""),
        "has_validated_figures": bool(entry.get("has_validated_figures", 0)),
        "last_ingested_at": entry.get("last_ingested_at", ""),
    }


def get_sheet_entity_summary(
    conn: sqlite3.Connection,
    file_reference: str,
    sheet_name: str,
) -> dict:
    """Return the entity summary for one sheet."""
    return summarize_entities_for_sheet(conn, file_reference, sheet_name)


def find_relevant_entities(
    conn: sqlite3.Connection,
    file_reference: str,
    question: str,
    limit: int = 20,
    prefer_validated: bool = True,
) -> list[dict]:
    """Return question-ranked entity hits with a validated-first fallback."""
    hits = lookup_question_entities(conn, file_reference, question, limit=max(limit * 3, limit))
    if prefer_validated:
        validated_hits = [hit for hit in hits if hit.get("is_validated")]
        numeric_hits = [
            hit for hit in hits
            if hit.get("numeric_value") is not None
            and hit.get("entity_type") in {"VALIDATED_FIGURE", "TAX_AMOUNT", "CURRENCY_TOTAL"}
        ]
        hits = validated_hits or numeric_hits or hits
    if hits:
        return hits[:limit]

    fallback_hits = lookup_entities(
        conn,
        file_reference,
        entity_types=["VALIDATED_FIGURE", "TAX_AMOUNT", "CURRENCY_TOTAL"],
        validated_only=prefer_validated,
        limit=limit,
    )
    if fallback_hits or prefer_validated:
        return fallback_hits
    return lookup_entities(
        conn,
        file_reference,
        entity_types=["VALIDATED_FIGURE", "TAX_AMOUNT", "CURRENCY_TOTAL"],
        validated_only=False,
        limit=limit,
    )


def get_question_numeric_entities(
    conn: sqlite3.Connection,
    file_reference: str,
    question: str,
    limit: int = 8,
) -> list[dict]:
    """Return enriched numeric entity hits suited for later comparison or validation flows."""
    file_summary = get_file_index_summary(conn, file_reference)
    hits = find_relevant_entities(conn, file_reference, question, limit=max(limit * 2, limit))
    if not hits:
        hits = lookup_entities(
            conn,
            file_reference,
            entity_types=["VALIDATED_FIGURE", "TAX_AMOUNT", "CURRENCY_TOTAL"],
            validated_only=False,
            limit=max(limit * 2, limit),
        )

    enriched: list[dict] = []
    for hit in hits:
        if hit.get("numeric_value") is None:
            continue
        sheet_summary = summarize_entities_for_sheet(conn, file_reference, hit.get("sheet_name", ""))
        enriched.append(
            {
                **hit,
                "file_name": file_summary.get("file_name") or Path(file_reference).name,
                "file_path": file_summary.get("file_path") or str(Path(file_reference).expanduser().resolve()),
                "company_name": sheet_summary.get("company_name") or file_summary.get("company_name", ""),
                "fiscal_year": sheet_summary.get("fiscal_year") or file_summary.get("fiscal_year", ""),
                "period": sheet_summary.get("period") or file_summary.get("period", ""),
                "has_validated_figures": bool(
                    sheet_summary.get("has_validated_figures") or file_summary.get("has_validated_figures")
                ),
            }
        )

    preferred = [
        row for row in enriched
        if row.get("entity_type") == "VALIDATED_FIGURE" or row.get("is_validated")
    ]
    if preferred:
        enriched = preferred + [row for row in enriched if row not in preferred]
    return enriched[:limit]


def rank_sheet_candidates(
    question: str,
    fingerprints: list[dict],
    preferred_sheet_names: Optional[list[str]] = None,
    top_k: int = DEFAULT_CANDIDATE_SHEETS,
    db_path: str | None = None,
) -> list[dict]:
    """
    Rank likely candidate sheets for a question.

    Returns a list of dicts with:
        - fingerprint
        - sheet_name
        - score
        - method
    """
    if not fingerprints:
        return []

    candidate_fingerprints = fingerprints
    if preferred_sheet_names:
        preferred_lookup = {name.casefold() for name in preferred_sheet_names if name}
        filtered = [
            fp for fp in fingerprints
            if fp.get("sheet_name", "").casefold() in preferred_lookup
        ]
        if filtered:
            candidate_fingerprints = filtered
        else:
            logger.info(
                "Vorgeplante Blaetter nicht im Schema gefunden - automatische Blattauswahl wird verwendet."
            )

    if len(candidate_fingerprints) == 1:
        only_fp = candidate_fingerprints[0]
        return [{
            "fingerprint": only_fp,
            "sheet_name": only_fp["sheet_name"],
            "score": 1.0,
            "method": "direct",
        }]

    try:
        model = get_embedding_model()
    except Exception as exc:
        logger.warning(
            "Lokales Embedding-Modell fuer Blattauswahl nicht verfuegbar: %s. "
            "Es wird eine rein lokale Textheuristik verwendet.",
            exc,
        )
        log_runtime_event(
            "text_to_sql",
            "sheet_ranking",
            "cpu_only",
            {
                "mode": "lexical_fallback",
                "candidate_count": len(candidate_fingerprints),
                "reason": str(exc),
            },
        )
        ranked = _rank_sheet_candidates_lexical(question, candidate_fingerprints)
    else:
        question_tokens = _expand_query_tokens(_tokenize_for_match(question))
        device = get_preferred_torch_device()
        log_runtime_event(
            "text_to_sql",
            "sheet_ranking",
            "gpu_cuda" if device == "cuda" else "cpu_only",
            {
                "mode": "hybrid_embedding",
                "candidate_count": len(candidate_fingerprints),
                "device": device,
            },
        )
        question_emb = model.encode([question], normalize_embeddings=True)
        cache_keys = [_sheet_embedding_cache_key(fp) for fp in candidate_fingerprints]
        persisted = _load_persisted_sheet_embeddings(cache_keys, db_path=db_path)
        _sheet_embedding_cache.update(persisted)
        missing_indices = [
            index for index, cache_key in enumerate(cache_keys)
            if cache_key not in _sheet_embedding_cache
        ]
        if missing_indices:
            missing_texts = [
                _sheet_text_for_embedding(candidate_fingerprints[index])
                for index in missing_indices
            ]
            missing_embs = model.encode(missing_texts, normalize_embeddings=True)
            persist_entries = []
            for index, embedding in zip(missing_indices, missing_embs):
                _sheet_embedding_cache[cache_keys[index]] = embedding
                persist_entries.append((candidate_fingerprints[index], cache_keys[index], embedding))
            _store_persisted_sheet_embeddings(persist_entries, db_path=db_path)

        sheet_embs = np.vstack([
            _sheet_embedding_cache[cache_key]
            for cache_key in cache_keys
        ])
        scores = np.dot(sheet_embs, question_emb.T).flatten()
        ranked = sorted(
            (
                {
                    "fingerprint": fp,
                    "sheet_name": fp["sheet_name"],
                    "score": (
                        float(score)
                        + (_sheet_lexical_score(question_tokens, fp) * 0.75)
                        + _sheet_role_bias(question_tokens, fp["sheet_name"])
                    ),
                    "method": "hybrid_embedding",
                }
                for fp, score in zip(candidate_fingerprints, scores)
            ),
            key=lambda item: item["score"],
            reverse=True,
        )

    top_ranked = ranked[:max(1, top_k)]
    if top_ranked:
        logger.info(
            "Blattkandidaten: %s",
            ", ".join(
                f"{item['sheet_name']} ({item['score']:.3f}, {item['method']})"
                for item in top_ranked
            ),
        )
    return top_ranked


def resolve_sheet_name(question: str, fingerprints: list[dict]) -> list[dict]:
    """Backward-compatible helper returning the top one or two sheet fingerprints."""
    ranked = rank_sheet_candidates(question, fingerprints, top_k=2)
    return [item["fingerprint"] for item in ranked]


def _file_table_prefix(file_name: str, file_path: str | None = None) -> str:
    """Build the stable table prefix used during ingestion."""
    stem = Path(file_name).stem
    if not file_path:
        return stem
    digest = hashlib.sha1(file_path.encode("utf-8")).hexdigest()[:8]
    return f"{stem}_{digest}"


def _sanitize_identifier_part(value: str) -> str:
    """Sanitize one identifier component for SQLite naming."""
    safe = re.sub(r"[^a-zA-Z0-9_äöüÄÖÜß]", "_", value)
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe or "t"


def _legacy_truncated_table_name(
    file_name: str,
    sheet_name: str,
    file_path: str | None = None,
) -> str:
    """Return the old truncation-based table name for legacy lookups."""
    raw = f"{_file_table_prefix(file_name, file_path)}__{sheet_name}"
    safe = _sanitize_identifier_part(raw)
    if safe and safe[0].isdigit():
        safe = f"t_{safe}"
    return safe[:60]


def _sanitize_table_name(file_name: str, sheet_name: str, file_path: str | None = None) -> str:
    """Mirror the stable table naming from schema discovery."""
    prefix = _sanitize_identifier_part(_file_table_prefix(file_name, file_path))
    sheet = _sanitize_identifier_part(sheet_name)
    leading = "t_" if prefix and prefix[0].isdigit() else ""
    full_name = f"{leading}{prefix}__{sheet}"

    if len(full_name) <= 60:
        return full_name

    digest_source = f"{file_name}|{file_path or ''}|{sheet_name}"
    digest = hashlib.sha1(digest_source.encode("utf-8")).hexdigest()[:8]
    reserved = len(leading) + len("__") + len("_") + len(digest)
    remaining = max(8, 60 - reserved)
    sheet_budget = min(len(sheet), max(12, remaining // 3))
    prefix_budget = max(1, remaining - sheet_budget)

    if prefix_budget + sheet_budget > remaining:
        sheet_budget = max(1, remaining - prefix_budget)

    return f"{leading}{prefix[:prefix_budget]}__{sheet[:sheet_budget]}_{digest}"


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True when a SQLite table exists."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_has_column(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    """Return True when a SQLite table exposes the requested column."""
    try:
        rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return False
    return any(str(row[1] or "").casefold() == str(column_name or "").casefold() for row in rows)


def resolve_table_name(conn: sqlite3.Connection, fingerprint: dict) -> str:
    """Resolve the preferred SQLite table name for a fingerprint, with legacy fallback."""
    file_name = fingerprint["file_name"]
    sheet_name = fingerprint["sheet_name"]
    file_path = fingerprint.get("file_path")

    candidates = [
        _sanitize_table_name(file_name, sheet_name, file_path),
        _sanitize_table_name(file_name, sheet_name),
        _legacy_truncated_table_name(file_name, sheet_name, file_path),
        _legacy_truncated_table_name(file_name, sheet_name),
    ]

    seen: set[str] = set()
    for table_name in candidates:
        if table_name in seen:
            continue
        seen.add(table_name)
        if _table_exists(conn, table_name):
            return table_name

    return candidates[0]


def get_schema_context(conn: sqlite3.Connection, fingerprint: dict) -> str:
    """Build a compact schema context string for SQL generation."""
    table_name = resolve_table_name(conn, fingerprint)
    headers = json.loads(fingerprint.get("raw_headers", "[]"))
    semantic = json.loads(fingerprint.get("semantic_descriptions", "{}"))
    types = json.loads(fingerprint.get("data_types", "{}"))
    row_count = fingerprint.get("row_count", 0)

    column_lines = []
    for header in headers:
        desc = semantic.get(header, "")
        dtype = types.get(header, "")
        column_lines.append(f"  - {header} ({dtype}): {desc}")

    samples = get_sample_rows(conn, table_name)
    sample_text = ""
    if samples:
        sample_text = "\nBeispielzeilen:\n"
        for index, row in enumerate(samples, 1):
            row_text = ", ".join(f"{key}: {value}" for key, value in row.items() if value is not None)
            sample_text += f"  Zeile {index}: {row_text}\n"

    return (
        f'Tabellenname: "{table_name}"\n'
        f"Blattname: {fingerprint['sheet_name']}\n"
        f"Datei: {fingerprint['file_name']}\n"
        f"Zeilenanzahl: {row_count}\n"
        f"Spalten:\n"
        + "\n".join(column_lines)
        + sample_text
    )


SQL_GENERATION_PROMPT = PromptTemplate(
    input_variables=["question", "schema_context"],
    template=(
        "Du bist ein SQL-Experte fuer SQLite. Generiere ausschliesslich einen validen "
        "SELECT-Befehl basierend auf dem angegebenen Schema.\n"
        "Antworte nur mit dem SQL-Befehl.\n\n"
        "Wichtige Regeln:\n"
        "- Verwende nur die angegebenen Spaltennamen exakt wie angegeben.\n"
        "- Setze Spaltennamen mit Leerzeichen oder Sonderzeichen in doppelte Anfuehrungszeichen.\n"
        "- Nur SELECT, kein INSERT, UPDATE, DELETE, DROP oder CREATE.\n"
        "- Verwende LIKE mit % fuer unscharfe Textsuche.\n"
        "- Beachte, dass Zahlenwerte als Text gespeichert sein koennen.\n\n"
        "Schema:\n{schema_context}\n\n"
        "Frage: {question}\n\n"
        "SQL:"
    ),
)

ANSWER_FORMAT_PROMPT = PromptTemplate(
    input_variables=["question", "sql_result"],
    template=(
        "Formuliere das SQL-Ergebnis als praezise deutsche Antwort.\n"
        "Keine Spekulationen. Nur das, was im Ergebnis steht.\n"
        "Wenn das Ergebnis leer ist, sage: 'Kein Ergebnis fuer diese Abfrage gefunden.'\n"
        "Antworte in 1-3 Saetzen.\n\n"
        "Frage: {question}\n\n"
        "SQL-Ergebnis:\n{sql_result}\n\n"
        "Antwort auf Deutsch:"
    ),
)

FORBIDDEN_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|REPLACE|MERGE|GRANT|REVOKE|EXEC|EXECUTE)\b",
    re.IGNORECASE,
)
TABLE_REFERENCE_RE = re.compile(
    r'\b(?:FROM|JOIN)\s+(?:"([^"]+)"|([\w$]+))',
    re.IGNORECASE,
)
DISALLOWED_TABLES = {
    "sqlite_master",
    "sqlite_schema",
    "schema_fingerprints",
    # Central localki.sqlite3 bookkeeping (3.1) shares the file with the
    # engine store — never answerable by generated SQL.
    "schema_migrations",
    "source_documents",
    "source_versions",
    "ingestion_jobs",
    "audit_events",
    # OCR results (5.3). ERKANNT values reach an answer only through
    # documents.beleg_fields, which badges them; generated SQL would strip
    # the badge and launder a read-off-a-picture number into a queried one.
    "ocr_pages",
    "ocr_fields",
}


def _extract_referenced_tables(sql: str) -> set[str]:
    """Extract table names referenced after FROM or JOIN."""
    tables: set[str] = set()
    for quoted_name, bare_name in TABLE_REFERENCE_RE.findall(sql):
        table_name = (quoted_name or bare_name).strip()
        if table_name:
            tables.add(table_name)
    return tables


def validate_sql(sql: str, allowed_tables: set[str]) -> bool:
    """Validate that the SQL is a safe SELECT statement against allowed tables."""
    if not sql or not sql.strip():
        return False

    cleaned = sql.strip().lstrip("-").strip()
    if not cleaned.upper().startswith("SELECT"):
        logger.warning("SQL beginnt nicht mit SELECT: %s", cleaned[:80])
        return False

    if FORBIDDEN_SQL.search(sql):
        logger.warning("Verbotene SQL-Operation erkannt: %s", sql[:120])
        return False

    stripped = sql.strip().rstrip(";")
    if ";" in stripped:
        logger.warning("Mehrere SQL-Statements erkannt - nur einzelne SELECTs sind erlaubt.")
        return False

    referenced_tables = _extract_referenced_tables(sql)
    if not referenced_tables:
        logger.warning("SQL referenziert keine auswertbare Datentabelle.")
        return False

    disallowed = {name.casefold() for name in DISALLOWED_TABLES}
    if any(table.casefold() in disallowed for table in referenced_tables):
        logger.warning("Interne SQLite-Tabelle im SQL erkannt: %s", sql[:120])
        return False

    allowed_lower = {table.casefold() for table in allowed_tables}
    invalid_tables = [table for table in referenced_tables if table.casefold() not in allowed_lower]
    if invalid_tables:
        logger.warning(
            "SQL referenziert nicht erlaubte Tabellen: %s (erlaubt: %s)",
            ", ".join(invalid_tables),
            ", ".join(sorted(allowed_tables)),
        )
        return False

    return True


def _clean_sql_response(raw: str) -> str:
    """Extract a single SQL statement from the LLM output."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:sql)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    select_match = re.search(r"(SELECT\s.+)", cleaned, re.IGNORECASE | re.DOTALL)
    if select_match:
        cleaned = select_match.group(1)

    return cleaned.rstrip(";").strip()


def _inject_aggregation_total_filter(sql: str, *, subtotal_guard_sql: str | None = None) -> str:
    """Deterministically append the default total-row guard to aggregation SQL."""
    cleaned = sql.strip().rstrip(";")
    if not cleaned:
        return cleaned
    guards: list[str] = []
    if not re.search(
        r"(?:\bis_total\s*=\s*0\b|COALESCE\s*\(\s*is_total\s*,\s*0\s*\)\s*=\s*0)",
        cleaned,
        re.IGNORECASE,
    ):
        guards.append("COALESCE(is_total, 0) = 0")
    if subtotal_guard_sql:
        if "is_subtotal" in subtotal_guard_sql.casefold():
            has_subtotal_guard = re.search(
                r"(?:\bis_subtotal\s*=\s*0\b|COALESCE\s*\(\s*is_subtotal\s*,\s*0\s*\)\s*=\s*0)",
                cleaned,
                re.IGNORECASE,
            )
        else:
            has_subtotal_guard = re.search(
                r"COALESCE\s*\(\s*total_kind\s*,\s*''\s*\)\s*!=\s*'subtotal'",
                cleaned,
                re.IGNORECASE,
            )
        if not has_subtotal_guard:
            guards.append(subtotal_guard_sql)
    if not guards:
        return cleaned

    clause_match = re.search(r"\b(GROUP\s+BY|ORDER\s+BY|LIMIT|HAVING)\b", cleaned, re.IGNORECASE)
    if clause_match:
        head = cleaned[:clause_match.start()].rstrip()
        tail = cleaned[clause_match.start():]
    else:
        head = cleaned
        tail = ""

    if re.search(r"\bWHERE\b", head, re.IGNORECASE):
        head = f"{head} AND {' AND '.join(guards)}"
    else:
        head = f"{head} WHERE {' AND '.join(guards)}"
    return f"{head} {tail}".strip()


def _get_read_only_clone(conn: sqlite3.Connection) -> sqlite3.Connection | None:
    """Open a read-only clone of the current SQLite database when possible."""
    try:
        db_list = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return None

    db_path = ""
    for row in db_list:
        if len(row) >= 3 and row[1] == "main":
            db_path = str(row[2] or "")
            break

    if not db_path or db_path == ":memory:":
        return None

    clone = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True)
    clone.row_factory = conn.row_factory
    return clone


def execute_sql(conn: sqlite3.Connection, sql: str) -> tuple[list[dict], list[str]]:
    """Execute a validated SELECT query."""
    read_only_conn = _get_read_only_clone(conn)
    active_conn = read_only_conn or conn
    try:
        log_runtime_event(
            "text_to_sql",
            "execute_sql",
            "cpu_only",
            {
                "mode": "sqlite_read_only" if read_only_conn is not None else "sqlite_direct",
                "sql_preview": sql[:300],
            },
        )
        cursor = active_conn.execute(sql)
        columns = [desc[0] for desc in cursor.description]
        rows = cursor.fetchall()
        return [dict(zip(columns, row)) for row in rows], columns
    finally:
        if read_only_conn is not None:
            read_only_conn.close()


SQL_SINGLE_METRIC_RE = re.compile(
    r"""
    ^\s*SELECT\s+
    (?P<select>.+?)
    \s+FROM\s+
    (?P<table>"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$]*)
    (?P<tail>\s+.*)?$
    """,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
SQL_SINGLE_METRIC_EXPR_RE = re.compile(
    r"""
    ^\s*
    (?:
        (?P<func>SUM|AVG|MIN|MAX|COUNT)\s*\(\s*(?P<agg_col>\*|"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$ ]*)\s*\)
        |
        (?P<plain_col>"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$ ]*)
    )
    (?:\s+AS\s+(?:"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$]*))?
    \s*$
    """,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
SQL_SIMPLE_SELECT_COLUMN_RE = re.compile(
    r"""
    ^\s*
    (?:"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$ ]*)
    (?:\s+AS\s+(?:"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$]*))?
    \s*$
    """,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
SQL_SIMPLE_SELECT_CONSTANT_RE = re.compile(
    r"""
    ^\s*
    \d+(?:\.\d+)?
    \s+AS\s+(?:"[^"]+"|\[[^\]]+\]|[A-Za-z_][\w$]*)
    \s*$
    """,
    re.IGNORECASE | re.DOTALL | re.VERBOSE,
)


def _unquote_sql_identifier(identifier: str) -> str:
    """Strip common SQL identifier quoting."""
    text = str(identifier or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    if len(text) >= 2 and text[0] == "[" and text[-1] == "]":
        return text[1:-1]
    return text


def _quote_sql_identifier(identifier: str) -> str:
    """Quote a SQLite identifier after it has been matched against table metadata."""
    return '"' + str(identifier).replace('"', '""') + '"'


def _parse_single_metric_sql(sql: str) -> tuple[str, str, str] | None:
    """Return (metric_column, table_name, tail_sql) for simple single-metric SELECTs."""
    match = SQL_SINGLE_METRIC_RE.match(str(sql or "").strip())
    if not match:
        return None

    if re.search(r"\bJOIN\b|\bUNION\b|\bHAVING\b|\bGROUP\s+BY\b", str(sql), re.IGNORECASE):
        return None

    select_text = str(match.group("select") or "")
    select_parts = [part.strip() for part in select_text.split(",") if part.strip()]
    if not select_parts:
        return None
    metric_part = select_parts[-1]
    for part in reversed(select_parts):
        candidate_match = SQL_SINGLE_METRIC_EXPR_RE.match(part)
        if candidate_match and candidate_match.group("agg_col"):
            metric_part = part
            break

    if any(
        part != metric_part
        and SQL_SIMPLE_SELECT_COLUMN_RE.match(part) is None
        and SQL_SIMPLE_SELECT_CONSTANT_RE.match(part) is None
        for part in select_parts
    ):
        return None

    select_match = SQL_SINGLE_METRIC_EXPR_RE.match(metric_part)
    if not select_match:
        return None

    metric_column = _unquote_sql_identifier(
        select_match.group("agg_col") or select_match.group("plain_col") or ""
    )
    table_name = _unquote_sql_identifier(match.group("table") or "")
    tail_sql = str(match.group("tail") or "")
    if not metric_column or not table_name:
        return None
    return metric_column, table_name, tail_sql


def _parse_single_aggregation_sql(sql: str) -> tuple[str, str, str, str] | None:
    """Return (func, metric_column, table_name, tail_sql) for simple aggregate SQL."""
    match = SQL_SINGLE_METRIC_RE.match(str(sql or "").strip())
    if not match:
        return None
    if re.search(r"\bJOIN\b|\bUNION\b|\bHAVING\b|\bGROUP\s+BY\b", str(sql), re.IGNORECASE):
        return None

    select_text = str(match.group("select") or "").strip()
    select_match = SQL_SINGLE_METRIC_EXPR_RE.match(select_text)
    if not select_match:
        return None

    func = str(select_match.group("func") or "").upper()
    if func not in {"SUM", "AVG", "COUNT", "MIN", "MAX"}:
        return None

    metric_column = _unquote_sql_identifier(select_match.group("agg_col") or "")
    table_name = _unquote_sql_identifier(match.group("table") or "")
    tail_sql = str(match.group("tail") or "")
    if not metric_column or not table_name:
        return None
    return func, metric_column, table_name, tail_sql


def _resolve_table_column_name(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
) -> str | None:
    """Resolve a generated column name against SQLite table metadata."""
    try:
        rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    wanted = str(column_name or "").casefold()
    for row in rows:
        actual = str(row[1] or "")
        if actual.casefold() == wanted:
            return actual
    return None


def _column_has_numeric_values(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
) -> bool:
    """Return True when a flat-table column contains numeric SQLite values."""
    quoted_table = _quote_sql_identifier(table_name)
    quoted_column = _quote_sql_identifier(column_name)
    try:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS numeric_count
            FROM {quoted_table}
            WHERE {quoted_column} IS NOT NULL
              AND typeof({quoted_column}) IN ('integer', 'real')
            """
        ).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and int(row[0] or 0) > 0)


def _detect_exact_lookup_sql(
    conn: sqlite3.Connection,
    question: str,
    table_name: str,
) -> str | None:
    """Build direct SQL for clear equality lookups like 'for OrderID 4'."""
    try:
        pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    columns = [str(row[1] or "") for row in pragma_rows]
    if not columns:
        return None

    question_text = str(question or "")
    key_column = None
    key_value = None
    for column in columns:
        match = re.search(
            rf"\b(?:for|fuer|für)?\s*{re.escape(column)}\s*(?:=|is|ist)?\s*(-?\d+(?:[.,]\d+)?)\b",
            question_text,
            re.IGNORECASE,
        )
        if match:
            key_column = column
            key_value = match.group(1).replace(",", ".")
            break
    if not key_column or key_value is None:
        return None

    normalized = question_text.casefold()
    value_column = next(
        (col for col in columns if col != key_column and col.casefold() in normalized),
        None,
    )
    if not value_column:
        return None

    return (
        f"SELECT {_quote_sql_identifier(value_column)} AS scalar_value "
        f"FROM {_quote_sql_identifier(table_name)} "
        f"WHERE {_quote_sql_identifier(key_column)} = {key_value} "
        f"LIMIT 1"
    )


def _detect_date_range_aggregation_sql(
    conn: sqlite3.Connection,
    question: str,
    table_name: str,
) -> str | None:
    """Build direct SUM SQL for clear ISO date ranges."""
    dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", str(question or ""))
    if len(dates) < 2 or "sum" not in str(question or "").casefold() and "summe" not in str(question or "").casefold():
        return None
    try:
        pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    columns = [str(row[1] or "") for row in pragma_rows]
    if not columns:
        return None

    normalized = str(question or "").casefold()
    metric_column = next((col for col in columns if col.casefold() in normalized), None)
    date_column = next((col for col in columns if col.casefold() == "date"), None)
    if not metric_column or not date_column:
        return None
    if not _column_has_numeric_values(conn, table_name, metric_column):
        return None

    start_date, end_date = sorted(dates[:2])
    return (
        f"SELECT SUM({_quote_sql_identifier(metric_column)}) AS total_value, "
        f"1.0 AS confidence "
        f"FROM {_quote_sql_identifier(table_name)} "
        f"WHERE {_quote_sql_identifier(date_column)} BETWEEN '{start_date}' AND '{end_date}'"
    )


def _detect_percentage_ratio_sql(
    conn: sqlite3.Connection,
    question: str,
    table_name: str,
) -> str | None:
    """Build direct percentage SQL for SUM(numerator) / SUM(denominator)."""
    question_text = str(question or "")
    normalized = question_text.casefold()
    if not (("prozent" in normalized or "percent" in normalized) and ("geteilt" in normalized or "/" in normalized)):
        return None
    try:
        pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    columns = [str(row[1] or "") for row in pragma_rows]
    numeric_columns = sorted(
        (
            column for column in columns
            if column.casefold() in normalized and _column_has_numeric_values(conn, table_name, column)
        ),
        key=lambda column: normalized.find(column.casefold()),
    )
    if len(numeric_columns) < 2:
        return None

    numerator, denominator = numeric_columns[:2]
    return (
        f"SELECT ROUND((SUM({_quote_sql_identifier(numerator)}) * 100.0) / "
        f"NULLIF(SUM({_quote_sql_identifier(denominator)}), 0), 2) AS percentage_value, "
        f"1.0 AS confidence "
        f"FROM {_quote_sql_identifier(table_name)}"
    )


def _detect_top_n_sql(
    conn: sqlite3.Connection,
    question: str,
    table_name: str,
) -> str | None:
    """Build direct ORDER BY/LIMIT SQL for Top N column questions."""
    question_text = str(question or "")
    normalized = question_text.casefold()
    match = re.search(r"\btop\s+(\d+)\b", normalized)
    if not match:
        return None
    limit = max(1, min(20, int(match.group(1))))
    try:
        pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    columns = [str(row[1] or "") for row in pragma_rows]
    metric_column = next(
        (
            column for column in columns
            if column.casefold() in normalized and _column_has_numeric_values(conn, table_name, column)
        ),
        None,
    )
    if not metric_column:
        return None
    quoted_metric = _quote_sql_identifier(metric_column)
    return (
        f"SELECT {quoted_metric} AS top_value, 1.0 AS confidence "
        f"FROM {_quote_sql_identifier(table_name)} "
        f"WHERE {quoted_metric} IS NOT NULL "
        f"ORDER BY {quoted_metric} DESC "
        f"LIMIT {limit}"
    )


def _detect_two_column_sum_difference_sql(
    conn: sqlite3.Connection,
    question: str,
    table_name: str,
) -> str | None:
    """Build direct SQL for SUM(col_a) - SUM(col_b) questions."""
    question_text = str(question or "")
    normalized = question_text.casefold()
    if not (("minus" in normalized or "-" in normalized) and ("sum" in normalized or "summe" in normalized)):
        return None
    try:
        pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    columns = [str(row[1] or "") for row in pragma_rows]
    numeric_columns = sorted(
        (
            column for column in columns
            if column.casefold() in normalized and _column_has_numeric_values(conn, table_name, column)
        ),
        key=lambda column: normalized.find(column.casefold()),
    )
    if len(numeric_columns) < 2:
        return None
    left_column, right_column = numeric_columns[:2]
    return (
        f"SELECT SUM({_quote_sql_identifier(left_column)}) - "
        f"SUM({_quote_sql_identifier(right_column)}) AS difference_value, "
        f"1.0 AS confidence "
        f"FROM {_quote_sql_identifier(table_name)}"
    )


def _detect_null_count_sql(
    conn: sqlite3.Connection,
    question: str,
    table_name: str,
) -> str | None:
    """Build direct COUNT SQL for empty/null cell questions."""
    question_text = str(question or "")
    normalized = question_text.casefold()
    if not any(token in normalized for token in ("leer", "leere", "empty", "null", "missing")):
        return None
    try:
        pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    columns = [str(row[1] or "") for row in pragma_rows]
    target_column = next((column for column in columns if column.casefold() in normalized), None)
    if not target_column:
        return None
    quoted_column = _quote_sql_identifier(target_column)
    return (
        f"SELECT COUNT(*) AS count_value, 1.0 AS confidence "
        f"FROM {_quote_sql_identifier(table_name)} "
        f"WHERE {quoted_column} IS NULL OR TRIM(CAST({quoted_column} AS TEXT)) = ''"
    )


def _detect_cross_sheet_sum_sql(
    conn: sqlite3.Connection,
    question: str,
    fingerprints: list[dict],
) -> tuple[str, str] | None:
    """Build direct SQL for SUMs across explicitly mentioned sheets."""
    question_text = str(question or "")
    normalized = question_text.casefold()
    if not (("plus" in normalized or "+" in normalized) and ("sum" in normalized or "summe" in normalized)):
        return None

    parts: list[tuple[int, str, str, str]] = []
    for fingerprint in fingerprints:
        sheet_name = str(fingerprint.get("sheet_name", "") or "")
        sheet_pos = normalized.find(sheet_name.casefold())
        if sheet_pos < 0:
            continue
        table_name = resolve_table_name(conn, fingerprint)
        try:
            pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        except sqlite3.Error:
            continue
        columns = [str(row[1] or "") for row in pragma_rows]
        metric_column = next(
            (
                column for column in columns
                if column.casefold() in normalized and _column_has_numeric_values(conn, table_name, column)
            ),
            None,
        )
        if metric_column:
            parts.append((sheet_pos, sheet_name, table_name, metric_column))

    if len(parts) < 2:
        return None

    parts.sort(key=lambda item: item[0])
    sum_terms = [
        f"(SELECT SUM({_quote_sql_identifier(metric_column)}) FROM {_quote_sql_identifier(table_name)})"
        for _, _, table_name, metric_column in parts
    ]
    selected_sheets = ", ".join(sheet_name for _, sheet_name, _, _ in parts)
    return (
        f"SELECT {' + '.join(sum_terms)} AS total_value, 1.0 AS confidence",
        selected_sheets,
    )


def _build_flat_table_aggregation_sql(
    conn: sqlite3.Connection,
    sql: str,
    expected_table_name: str,
) -> str | None:
    """Allow simple aggregates on flat data tables only after validating the metric column."""
    parsed = _parse_single_aggregation_sql(sql)
    if parsed is None:
        return None

    func, metric_column, table_name, tail_sql = parsed
    if table_name.casefold() != expected_table_name.casefold():
        return None

    if func == "COUNT" and metric_column == "*":
        resolved_column = "*"
    else:
        resolved_column = _resolve_table_column_name(conn, expected_table_name, metric_column)
        if resolved_column is None:
            return None
        if func == "SUM" and not _column_has_numeric_values(conn, expected_table_name, resolved_column):
            return None

    alias_by_func = {
        "SUM": "total_value",
        "AVG": "average_value",
        "COUNT": "count_value",
        "MIN": "minimum_value",
        "MAX": "maximum_value",
    }
    alias = alias_by_func[func]
    aggregate_expr = "*" if resolved_column == "*" else _quote_sql_identifier(resolved_column)
    return (
        f"SELECT {func}({aggregate_expr}) AS {alias}, "
        f"1.0 AS confidence "
        f"FROM {_quote_sql_identifier(expected_table_name)}{tail_sql}"
    )


_QUESTION_AGGREGATION_FUNC_TOKENS: dict[str, set[str]] = {
    "SUM": {"summe"},
    "AVG": {
        "durchschnitt",
        "durchschnittlich",
        "durchschnittliche",
        "durchschnittlicher",
        "durchschnittlichen",
        "durchschnittliches",
        "mittelwert",
        "average",
    },
    "MAX": {"maximum", "max", "hoechste", "höchste", "hoechster", "höchster"},
    "MIN": {"minimum", "min", "niedrigste", "niedrigster", "kleinste", "kleinster"},
}
_QUESTION_FILTER_HINT_RE = re.compile(
    r"\d"
    r"|\bzwischen\b|\bgroesser\b|\bgrößer\b|\bgrösser\b|\bkleiner\b"
    r"|\bueber\b|\büber\b|\bunter\b|\bals\b"
    r"|\bplus\b|\bminus\b|\bmal\b|\bgeteilt\b|\bprozent\b|\bquote\b"
    r"|\bpro\b|\bje\b|\bohne\b|\bnur\b|\baußer\b|\bausser\b",
    re.IGNORECASE,
)


def _build_question_derived_aggregation_sql(
    conn: sqlite3.Connection,
    question: str,
    table_name: str,
) -> str | None:
    """Rebuild simple aggregate SQL deterministically from the question itself.

    Recovery for shape-rejected LLM SQL on tables without total metadata:
    only when the aggregation function is unambiguous, exactly one numeric
    column of the table is named in the question, and the question carries no
    filter/arithmetic signals. Anything less clean keeps the refusal path.
    """
    normalized = str(question or "").casefold()
    if not normalized or _QUESTION_FILTER_HINT_RE.search(normalized):
        return None

    question_words = set(re.findall(r"[a-zäöüß]+", normalized))
    matched_funcs = [
        func
        for func, tokens in _QUESTION_AGGREGATION_FUNC_TOKENS.items()
        if question_words & tokens
    ]
    if len(matched_funcs) != 1:
        return None
    func = matched_funcs[0]

    try:
        pragma_rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    except sqlite3.Error:
        return None
    columns = [str(row[1] or "") for row in pragma_rows]
    metric_candidates = [
        column
        for column in columns
        if column.casefold() in normalized
        and _column_has_numeric_values(conn, table_name, column)
    ]
    if len(metric_candidates) != 1:
        return None
    metric_column = metric_candidates[0]

    alias_by_func = {
        "SUM": "total_value",
        "AVG": "average_value",
        "MIN": "minimum_value",
        "MAX": "maximum_value",
    }
    return (
        f"SELECT {func}({_quote_sql_identifier(metric_column)}) AS {alias_by_func[func]}, "
        f"1.0 AS confidence "
        f"FROM {_quote_sql_identifier(table_name)}"
    )


def _coerce_numeric_value(value: Any) -> float | None:
    """Best-effort numeric coercion for provenance verification."""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _values_match_trustworthy(expected_value: Any, cell_row: sqlite3.Row | None) -> bool:
    """Return True when a workbook cell row matches the SQL-source value."""
    if cell_row is None:
        return False

    expected_numeric = _coerce_numeric_value(expected_value)
    cell_numeric = _coerce_numeric_value(cell_row["normalized_number"])
    if expected_numeric is not None and cell_numeric is not None:
        return abs(expected_numeric - cell_numeric) <= 1e-9

    expected_text = str(expected_value or "").strip()
    if not expected_text:
        return False

    for key in ("cached_value_text", "raw_value_text"):
        if str(cell_row[key] or "").strip() == expected_text:
            return True
    return False


def _resolve_generated_sql_source_cell_refs(
    conn: sqlite3.Connection,
    *,
    file_path: str,
    sheet_name: str,
    sql: str,
) -> list[str]:
    """
    Resolve workbook cell refs for a simple generated-SQL result.

    This is intentionally narrow: it only handles table-like single-metric SELECTs
    without joins/grouping, and only emits refs once the workbook cell values are
    verified against the SQL-source values.

    2.3: every ref comes from coordinates persisted at ingest time - the
    "__source_row" column of the data table plus the sheet_column_map entry of
    the metric column - joined against the stored workbook_cells snapshot. No
    coordinate is ever reconstructed from row positions; without persisted
    coordinates no citation is emitted.
    """
    if not file_path or not sheet_name or not sql:
        return []

    parsed = _parse_single_metric_sql(sql)
    if parsed is None:
        return []

    metric_column, table_name, tail_sql = parsed
    map_row = conn.execute(
        """
        SELECT column_index
        FROM sheet_column_map
        WHERE file_path = ?
          AND sheet_name = ?
          AND column_name = ? COLLATE NOCASE
        LIMIT 1
        """,
        (file_path, sheet_name, metric_column),
    ).fetchone()
    if map_row is None:
        return []

    column_index = int(map_row["column_index"])
    source_sql = (
        f'SELECT "__source_row" AS __source_row, "{metric_column}" AS __source_value '
        f'FROM "{table_name}"{tail_sql}'
    )

    try:
        source_rows, _ = execute_sql(conn, source_sql)
    except sqlite3.Error:
        # Data table without persisted coordinates (pre-2.3 ingest): no citation.
        return []

    resolved_refs: list[str] = []
    for source_row in source_rows:
        try:
            row_index = int(source_row.get("__source_row"))
        except (TypeError, ValueError):
            continue

        workbook_cell = conn.execute(
            """
            SELECT cell_ref, normalized_number, cached_value_text, raw_value_text
            FROM workbook_cells
            WHERE file_path = ?
              AND sheet_name = ?
              AND row_index = ?
              AND column_index = ?
            LIMIT 1
            """,
            (file_path, sheet_name, row_index, column_index),
        ).fetchone()
        if not _values_match_trustworthy(source_row.get("__source_value"), workbook_cell):
            continue
        cell_ref = str(workbook_cell["cell_ref"] or "")
        if cell_ref and cell_ref not in resolved_refs:
            resolved_refs.append(cell_ref)

    return resolved_refs


def format_german_number(value: Any) -> Any:
    """Format numeric values with German separators for answer presentation."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return f"{value:,}".replace(",", ".")
    if isinstance(value, float):
        if value == int(value) and abs(value) < 1e15:
            return format_german_number(int(value))
        formatted = f"{value:,.2f}"
        return formatted.replace(",", "TEMP").replace(".", ",").replace("TEMP", ".")
    return value


def format_result_rows_german(rows: list[dict]) -> list[dict]:
    """Apply German number formatting to all result rows."""
    return [{key: format_german_number(value) for key, value in row.items()} for row in rows]


def _render_answer_from_rows(question: str, rows: list[dict]) -> str:
    """Render deterministic rows into a short German answer with safe fallback."""
    if not rows:
        return "Kein Ergebnis fuer diese Abfrage gefunden."

    aggregate_aliases = (
        "total_value",
        "average_value",
        "count_value",
        "minimum_value",
        "maximum_value",
        "percentage_value",
        "difference_value",
    )
    if len(rows) == 1:
        row = rows[0]
        for alias in aggregate_aliases:
            value = row.get(alias)
            if value is not None:
                return f"{alias}: {value}"
    if rows and all("top_value" in row for row in rows):
        values = [str(row.get("top_value")) for row in rows if row.get("top_value") is not None]
        if values:
            return "top_value: " + ", ".join(values)

    try:
        answer_llm = get_answer_llm()
        log_runtime_event(
            "text_to_sql",
            "answer_rendering",
            "ollama_local",
            {
                "model": get_ollama_model(),
                "row_count": len(rows),
            },
        )
        display_rows = format_result_rows_german(rows[:20])
        sql_result_text = json.dumps(display_rows, ensure_ascii=False, indent=2, default=str)
        answer_prompt = ANSWER_FORMAT_PROMPT.format(
            question=question,
            sql_result=sql_result_text,
        )
        rendered_answer = answer_llm.invoke(answer_prompt).strip()
        if (
            not rendered_answer
            or ("kein ergebnis" in rendered_answer.casefold() and _rows_have_signal(rows))
        ):
            raise ValueError("LLM-Antwort war leer oder hat vorhandene Daten verworfen.")
        return rendered_answer
    except Exception as exc:
        logger.warning("Antwortformatierung fehlgeschlagen: %s", exc)
        display_rows = format_result_rows_german(rows[:5])
        if len(display_rows) == 1:
            row = display_rows[0]
            parts = [f"{key}: {value}" for key, value in row.items() if value is not None and value != ""]
            return "Ergebnis: " + ", ".join(parts)
        return f"{len(rows)} Ergebnisse gefunden."


def _row_has_signal(row: dict) -> bool:
    """Return True when a SQL row contains at least one non-empty value."""
    for value in row.values():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return True
    return False


def _rows_have_signal(rows: list[dict]) -> bool:
    """Return True when at least one result row contains meaningful data."""
    return any(_row_has_signal(row) for row in rows)


def _query_has_total_intent(question_tokens: set[str]) -> bool:
    """Return True when the user likely asks for totals/aggregates."""
    total_tokens = {"summe", "gesamt", "total", "subtotal", "zwischensumme", "ergebnis", "profit", "gewinn"}
    return bool(question_tokens & total_tokens)


def _query_has_aggregation_intent(question_tokens: set[str]) -> bool:
    """Return True when the question likely needs an aggregation-style route."""
    aggregation_tokens = {
        "summe",
        "gesamt",
        "insgesamt",
        "total",
        "durchschnitt",
        "durchschnittlich",
        "durchschnittliche",
        "durchschnittlicher",
        "durchschnittlichen",
        "durchschnittliches",
        "average",
        "mittelwert",
        "minimum",
        "maximum",
        "min",
        "max",
        "row",
        "rows",
        "zeile",
        "zeilen",
        "gesamtwert",
        "addiere",
        "aggregation",
    }
    return bool(question_tokens & aggregation_tokens)


def _is_generic_total_entity_label(label_text: str) -> bool:
    """Return True when a label is only a generic total marker."""
    tokens = _expand_german_token_variants(_tokenize_for_match(label_text))
    generic_tokens = {
        "total", "sum", "summe", "gesamt", "insgesamt", "subtotal", "zwischensumme",
        "result", "ergebnis", "profit", "gewinn",
    }
    return bool(tokens) and tokens <= generic_tokens


def _canonical_total_entity_key(row: dict) -> tuple[str, str, str]:
    """Build a compact key for comparing total rows that represent the same aggregate."""
    sheet_key = str(row.get("sheet_name", "") or "")
    section_key = _normalize_match_text(row.get("section_title", ""))
    label_key = _normalize_match_text(row.get("label_normalized", "") or row.get("label_text", ""))
    canonical_key = _normalize_match_text(
        row.get("canonical_label_base", "") or row.get("canonical_label", "")
    )
    header_key = _normalize_match_text(row.get("header_text", ""))
    period_key = _normalize_match_text(
        " | ".join(
            filter(
                None,
                [
                    row.get("period_key", ""),
                    row.get("period_text", ""),
                    row.get("quarter_hint", ""),
                    row.get("year_hint", ""),
                ],
            )
        )
    )
    total_kind = str(row.get("total_kind", "") or "")
    label_signal = label_key or canonical_key or header_key
    if section_key and (total_kind == "section_total" or not label_signal or _is_generic_total_entity_label(label_signal)):
        entity_key = section_key
    else:
        entity_key = label_signal or section_key
    return sheet_key, entity_key, period_key


def _canonical_total_section_key(row: dict) -> tuple[str, str, str]:
    """Build a coarser section key for section_total suppression next to explicit totals."""
    sheet_key = str(row.get("sheet_name", "") or "")
    section_key = _normalize_match_text(row.get("section_title", ""))
    period_key = _normalize_match_text(
        " | ".join(
            filter(
                None,
                [
                    row.get("period_key", ""),
                    row.get("period_text", ""),
                    row.get("quarter_hint", ""),
                    row.get("year_hint", ""),
                ],
            )
        )
    )
    entity_key = _canonical_total_entity_key(row)[1]
    return sheet_key, section_key or entity_key, period_key


def _prioritize_selected_canonical_rows(rows: list[dict]) -> list[dict]:
    """Put explicit totals first and suppress weaker aggregate variants around them."""
    explicit_rows = [row for row in rows if str(row.get("total_kind", "")) == "explicit_total"]
    if not explicit_rows:
        return rows

    explicit_entity_keys = {_canonical_total_entity_key(row) for row in explicit_rows}
    explicit_section_keys = {_canonical_total_section_key(row) for row in explicit_rows}

    filtered: list[dict] = []
    for row in rows:
        total_kind = str(row.get("total_kind", "") or "")
        entity_key = _canonical_total_entity_key(row)
        section_key = _canonical_total_section_key(row)
        if total_kind == "heuristic_total" and entity_key in explicit_entity_keys:
            continue
        if total_kind == "section_total" and (
            entity_key in explicit_entity_keys or section_key in explicit_section_keys
        ):
            continue
        filtered.append(row)

    filtered.sort(
        key=lambda item: (
            str(item.get("total_kind", "")) != "explicit_total",
            -float(item.get("_canonical_score", 0.0) or 0.0),
            -float(item.get("confidence", 0.0) or 0.0),
            str(item.get("sheet_name", "")),
            str(item.get("source_cell_ref", "")),
        ),
    )
    return filtered


def _total_kind_bonus(total_kind: str, has_total_intent: bool) -> float:
    """Prefer explicit totals over weaker heuristics for aggregate questions."""
    if not has_total_intent:
        return 0.0
    return {
        "explicit_total": 0.3,
        "subtotal": 0.22,
        "section_total": 0.14,
        "heuristic_total": 0.06,
    }.get(str(total_kind or ""), 0.0)


def _table_exists_quiet(conn: sqlite3.Connection, table_name: str) -> bool:
    """Return True when a table exists, swallowing operational errors."""
    try:
        return _table_exists(conn, table_name)
    except sqlite3.Error:
        return False


def _score_canonical_fact_row(
    question: str,
    question_tokens: set[str],
    question_years: set[str],
    question_quarters: set[str],
    row: dict,
    sheet_rank_bonus: float,
) -> float:
    """Score one canonical fact row against a numeric question."""
    label_tokens = _expand_german_token_variants(_tokenize_for_match(row.get("label_text", "")))
    canonical_tokens = _expand_german_token_variants(_tokenize_for_match(row.get("canonical_label", "")))
    header_tokens = _expand_german_token_variants(_tokenize_for_match(row.get("header_text", "")))
    section_tokens = _expand_german_token_variants(_tokenize_for_match(row.get("section_title", "")))
    has_total_intent = _query_has_total_intent(question_tokens)
    period_tokens = _expand_german_token_variants(
        _tokenize_for_match(
            " ".join(
                filter(
                    None,
                    [
                        row.get("period_text", ""),
                        row.get("period_key", ""),
                        row.get("period_grain", ""),
                        row.get("year_hint", ""),
                        row.get("quarter_hint", ""),
                    ],
                )
            )
        )
    )

    overlap_label = len(question_tokens & label_tokens) / max(1, len(question_tokens))
    overlap_canonical = len(question_tokens & canonical_tokens) / max(1, len(question_tokens))
    overlap_header = len(question_tokens & header_tokens) / max(1, len(question_tokens))
    overlap_section = len(question_tokens & section_tokens) / max(1, len(question_tokens))
    overlap_period = len(question_tokens & period_tokens) / max(1, len(question_tokens))

    score = float(row.get("confidence", 0.0) or 0.0)
    score += overlap_label * 1.6
    score += overlap_canonical * 1.1
    score += overlap_header * 1.2
    score += overlap_section * 0.8
    score += overlap_period * 0.6
    score += sheet_rank_bonus

    question_norm = _normalize_match_text(question)
    canonical_norm = _normalize_match_text(row.get("canonical_label", ""))
    label_norm = _normalize_match_text(row.get("label_normalized", "") or row.get("label_text", ""))
    header_norm = _normalize_match_text(row.get("header_text", ""))
    if canonical_norm and canonical_norm in question_norm:
        score += 0.55
    if label_norm and label_norm in question_norm:
        score += 0.8
    if header_norm and header_norm in question_norm:
        score += 0.55

    year_hint = str(row.get("year_hint", "") or "")
    quarter_hint = str(row.get("quarter_hint", "") or "").upper()
    if question_years and year_hint and year_hint in question_years:
        score += 0.45
    if question_quarters and quarter_hint and quarter_hint in question_quarters:
        score += 0.45

    if row.get("is_total") and has_total_intent:
        score += 0.25
    score += _total_kind_bonus(row.get("total_kind", ""), has_total_intent)
    if row.get("flagged"):
        score -= 0.4

    return round(score, 4)


def _query_canonical_facts(
    conn: sqlite3.Connection,
    question: str,
    fingerprints: list[dict],
    ranked_candidates: list[dict],
    top_k: int = CANONICAL_FACT_TOP_K,
    force_aggregation_guard: bool = False,
) -> dict | None:
    """Try deterministic lookup over canonical facts before generated sheet SQL."""
    if not fingerprints or not _table_exists_quiet(conn, CANONICAL_FACT_TABLE):
        return None

    question_tokens = _meaningful_query_tokens(question)
    aggregation_intent = _query_has_aggregation_intent(question_tokens)
    total_intent = force_aggregation_guard or _query_has_total_intent(question_tokens)
    canonical_has_is_total = _table_has_column(conn, CANONICAL_FACT_TABLE, "is_total")
    canonical_has_is_subtotal = _table_has_column(conn, CANONICAL_FACT_TABLE, "is_subtotal")
    canonical_has_total_kind = _table_has_column(conn, CANONICAL_FACT_TABLE, "total_kind")
    file_path = fingerprints[0].get("file_path", "")
    file_name = fingerprints[0].get("file_name", "")
    candidate_sheet_names = [fp["sheet_name"] for fp in fingerprints]
    placeholders = ",".join("?" for _ in candidate_sheet_names)
    base_sql = (
        f"SELECT * "
        f"FROM {CANONICAL_FACT_TABLE} "
        f"WHERE file_path = ? AND sheet_name IN ({placeholders})"
    )
    if total_intent:
        total_guards = []
        if canonical_has_is_total:
            total_guards.append("COALESCE(is_total, 0) != 0")
        if canonical_has_is_subtotal:
            total_guards.append("COALESCE(is_subtotal, 0) != 0")
        if canonical_has_total_kind:
            total_guards.append("COALESCE(total_kind, '') != ''")
        if total_guards:
            base_sql += f" AND ({' OR '.join(total_guards)})"
    elif aggregation_intent:
        if not canonical_has_is_total:
            return None
        base_sql += " AND COALESCE(is_total, 0) = 0"
        if canonical_has_is_subtotal:
            base_sql += " AND COALESCE(is_subtotal, 0) = 0"
        elif canonical_has_total_kind:
            base_sql += " AND COALESCE(total_kind, '') != 'subtotal'"
    params: list[Any] = [file_path, *candidate_sheet_names]
    try:
        read_only_conn = _get_read_only_clone(conn)
        active_conn = read_only_conn or conn
        try:
            cursor = active_conn.execute(base_sql, tuple(params))
            columns = [desc[0] for desc in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            if read_only_conn is not None:
                read_only_conn.close()
    except sqlite3.Error as exc:
        logger.warning("Kanonische Fakten konnten nicht gelesen werden: %s", exc)
        return None

    if not rows:
        return None

    rows = _apply_learning_to_canonical_rows(conn, file_path, fingerprints, rows)

    log_runtime_event(
        "text_to_sql",
        "canonical_fact_lookup",
        "cpu_only",
        {
            "row_pool": len(rows),
            "sheet_count": len(candidate_sheet_names),
            "table": CANONICAL_FACT_TABLE,
        },
    )

    question_years = set(QUESTION_YEAR_RE.findall(question))
    question_quarters = {match.upper() for match in QUESTION_QUARTER_RE.findall(question)}
    sheet_bonus_lookup = {
        item["sheet_name"]: max(0.0, 0.24 - (index * 0.07))
        for index, item in enumerate(ranked_candidates)
    }

    scored_rows: list[dict] = []
    for row in rows:
        score = _score_canonical_fact_row(
            question,
            question_tokens,
            question_years,
            question_quarters,
            row,
            sheet_bonus_lookup.get(row.get("sheet_name", ""), 0.0),
        )
        if score <= 0:
            continue
        scored_rows.append({**row, "_canonical_score": score})

    if not scored_rows:
        return None

    scored_rows.sort(
        key=lambda item: (
            item["_canonical_score"],
            float(item.get("confidence", 0.0) or 0.0),
            str(item.get("sheet_name", "")),
            str(item.get("source_cell_ref", "")),
        ),
        reverse=True,
    )

    best_score = scored_rows[0]["_canonical_score"]
    if best_score < 0.8:
        return None

    selected_pool = [
        row for row in scored_rows
        if row["_canonical_score"] >= max(0.8, best_score - 0.25)
    ]
    selected_pool = _prioritize_selected_canonical_rows(selected_pool)
    selected = selected_pool[:top_k]

    display_rows = []
    for row in selected:
        display_rows.append(
            {
                "sheet_name": row.get("sheet_name", ""),
                "source_cell_ref": row.get("source_cell_ref", ""),
                "label_text": row.get("label_text", ""),
                "canonical_label": row.get("canonical_label", ""),
                "label_normalized": row.get("label_normalized", ""),
                "header_text": row.get("header_text", ""),
                "period_text": row.get("period_text", ""),
                "period_grain": row.get("period_grain", ""),
                "period_key": row.get("period_key", ""),
                "year_hint": row.get("year_hint", ""),
                "quarter_hint": row.get("quarter_hint", ""),
                "section_title": row.get("section_title", ""),
                "currency_hint": row.get("currency_hint", ""),
                "value_numeric": row.get("value_numeric"),
                "formula_text": row.get("formula_text", ""),
                "total_kind": row.get("total_kind", ""),
                "confidence": row.get("confidence"),
                "flagged": row.get("flagged", 0),
                "flag_reason": row.get("flag_reason", ""),
            }
        )

    logger.info(
        "Kanonische Fakten verwendet: %s Treffer aus %s",
        len(display_rows),
        ", ".join(candidate_sheet_names),
    )
    return {
        "sql": base_sql,
        "rows": display_rows,
        "selected_sheet": selected[0].get("sheet_name", "") if selected else None,
        "candidate_sheets": candidate_sheet_names,
    }


def query_excel_data(
    question: str,
    file_reference: str,
    sheet_name: str | None = None,
    db_path: str | None = None,
    candidate_sheet_names: Optional[list[str]] = None,
    max_candidate_sheets: int = DEFAULT_CANDIDATE_SHEETS,
    *,
    validation_force_generated_sql: bool = False,
) -> dict:
    """
    Main entry point. Convert a German question to SQL and execute it.

    Extra result keys:
        - candidate_sheets
        - attempted_sheets
        - selected_sheet

    Validation-only override:
        - validation_force_generated_sql: bypass canonical-fact short-circuiting
          for explicit validation runs. Defaults to False.
    """
    result = {
        "success": False,
        "sql_generated": None,
        "result_rows": [],
        "result_count": 0,
        "answer_german": "Kein Ergebnis fuer diese Abfrage gefunden.",
        "error": None,
        "candidate_sheets": [],
        "attempted_sheets": [],
        "selected_sheet": None,
        "incomplete_sheets": [],
        "refusal_answer_german": None,
    }

    try:
        conn = get_db_connection(db_path)
    except FileNotFoundError as exc:
        result["error"] = str(exc)
        logger.error(str(exc))
        return result

    try:
        file_label = Path(file_reference).name if _looks_like_path(file_reference) else file_reference
        incomplete_sheets = _load_incomplete_sheets(conn, file_reference)
        result["incomplete_sheets"] = sorted(incomplete_sheets)
        fingerprints = load_schema_fingerprint(conn, file_reference, sheet_name)

        refusal_sheet = _select_incomplete_refusal_sheet(
            question, sheet_name, incomplete_sheets, has_fingerprints=bool(fingerprints)
        )
        if refusal_sheet is not None:
            return _apply_incomplete_refusal(
                result, refusal_sheet, incomplete_sheets[refusal_sheet], file_label
            )

        if not fingerprints:
            result["error"] = (
                f"Kein Schema gefunden fuer Datei '{file_label}'"
                + (f", Blatt '{sheet_name}'" if sheet_name else "")
                + ". Bitte zuerst die Datei importieren."
            )
            logger.warning(result["error"])
            return result

        if sheet_name is not None:
            ranked_candidates = [{
                "fingerprint": fp,
                "sheet_name": fp["sheet_name"],
                "score": 1.0,
                "method": "direct",
            } for fp in fingerprints]
        else:
            ranked_candidates = rank_sheet_candidates(
                question,
                fingerprints,
                preferred_sheet_names=candidate_sheet_names,
                top_k=max_candidate_sheets,
            )

        result["candidate_sheets"] = [item["sheet_name"] for item in ranked_candidates]
        result["attempted_sheets"] = list(result["candidate_sheets"])

        question_tokens = _meaningful_query_tokens(question)
        cross_sheet_sum = _detect_cross_sheet_sum_sql(conn, question, fingerprints)
        if cross_sheet_sum is not None:
            if incomplete_sheets:
                # A workbook-wide sum would silently omit the INCOMPLETE
                # sheet — that is exactly the partial result 2.1 forbids.
                first_incomplete = sorted(incomplete_sheets)[0]
                return _apply_incomplete_refusal(
                    result, first_incomplete, incomplete_sheets[first_incomplete], file_label
                )
            cross_sheet_sql, selected_sheets = cross_sheet_sum
            rows, _ = execute_sql(conn, cross_sheet_sql)
            if rows and _rows_have_signal(rows):
                result["success"] = True
                result["sql_generated"] = cross_sheet_sql
                result["result_rows"] = rows
                result["result_count"] = len(rows)
                result["selected_sheet"] = selected_sheets
                result["answer_german"] = _render_answer_from_rows(question, rows)
                return result

        null_count_hit = None
        for candidate in ranked_candidates:
            fingerprint = candidate["fingerprint"]
            sheet_name_candidate = fingerprint["sheet_name"]
            table_name = resolve_table_name(conn, fingerprint)
            null_count_sql = _detect_null_count_sql(conn, question, table_name)
            if not null_count_sql:
                continue
            rows, _ = execute_sql(conn, null_count_sql)
            if rows and _rows_have_signal(rows):
                null_count_hit = (sheet_name_candidate, null_count_sql, rows)
                break
        if null_count_hit is not None:
            selected_sheet, null_count_sql, rows = null_count_hit
            result["success"] = True
            result["sql_generated"] = null_count_sql
            result["result_rows"] = rows
            result["result_count"] = len(rows)
            result["selected_sheet"] = selected_sheet
            result["answer_german"] = _render_answer_from_rows(question, rows)
            return result

        two_column_hit = None
        for candidate in ranked_candidates:
            fingerprint = candidate["fingerprint"]
            sheet_name_candidate = fingerprint["sheet_name"]
            table_name = resolve_table_name(conn, fingerprint)
            two_column_sql = _detect_two_column_sum_difference_sql(conn, question, table_name)
            if not two_column_sql:
                continue
            rows, _ = execute_sql(conn, two_column_sql)
            if rows and _rows_have_signal(rows):
                two_column_hit = (sheet_name_candidate, two_column_sql, rows)
                break
        if two_column_hit is not None:
            selected_sheet, two_column_sql, rows = two_column_hit
            result["success"] = True
            result["sql_generated"] = two_column_sql
            result["result_rows"] = rows
            result["result_count"] = len(rows)
            result["selected_sheet"] = selected_sheet
            result["answer_german"] = _render_answer_from_rows(question, rows)
            return result

        top_n_hit = None
        for candidate in ranked_candidates:
            fingerprint = candidate["fingerprint"]
            sheet_name_candidate = fingerprint["sheet_name"]
            table_name = resolve_table_name(conn, fingerprint)
            top_n_sql = _detect_top_n_sql(conn, question, table_name)
            if not top_n_sql:
                continue
            rows, _ = execute_sql(conn, top_n_sql)
            if rows and _rows_have_signal(rows):
                top_n_hit = (sheet_name_candidate, top_n_sql, rows)
                break
        if top_n_hit is not None:
            selected_sheet, top_n_sql, rows = top_n_hit
            result["success"] = True
            result["sql_generated"] = top_n_sql
            result["result_rows"] = rows
            result["result_count"] = len(rows)
            result["selected_sheet"] = selected_sheet
            result["answer_german"] = _render_answer_from_rows(question, rows)
            return result

        percentage_hit = None
        for candidate in ranked_candidates:
            fingerprint = candidate["fingerprint"]
            sheet_name_candidate = fingerprint["sheet_name"]
            table_name = resolve_table_name(conn, fingerprint)
            percentage_sql = _detect_percentage_ratio_sql(conn, question, table_name)
            if not percentage_sql:
                continue
            rows, _ = execute_sql(conn, percentage_sql)
            if rows and _rows_have_signal(rows):
                percentage_hit = (sheet_name_candidate, percentage_sql, rows)
                break
        if percentage_hit is not None:
            selected_sheet, percentage_sql, rows = percentage_hit
            result["success"] = True
            result["sql_generated"] = percentage_sql
            result["result_rows"] = rows
            result["result_count"] = len(rows)
            result["selected_sheet"] = selected_sheet
            result["answer_german"] = _render_answer_from_rows(question, rows)
            return result

        date_range_hit = None
        for candidate in ranked_candidates:
            fingerprint = candidate["fingerprint"]
            sheet_name_candidate = fingerprint["sheet_name"]
            table_name = resolve_table_name(conn, fingerprint)
            date_range_sql = _detect_date_range_aggregation_sql(conn, question, table_name)
            if not date_range_sql:
                continue
            rows, _ = execute_sql(conn, date_range_sql)
            if rows and _rows_have_signal(rows):
                date_range_hit = (sheet_name_candidate, date_range_sql, rows)
                break
        if date_range_hit is not None:
            selected_sheet, date_range_sql, rows = date_range_hit
            result["success"] = True
            result["sql_generated"] = date_range_sql
            result["result_rows"] = rows
            result["result_count"] = len(rows)
            result["selected_sheet"] = selected_sheet
            result["answer_german"] = _render_answer_from_rows(question, rows)
            return result

        exact_lookup_hit = None
        for candidate in ranked_candidates:
            fingerprint = candidate["fingerprint"]
            sheet_name_candidate = fingerprint["sheet_name"]
            table_name = resolve_table_name(conn, fingerprint)
            exact_sql = _detect_exact_lookup_sql(conn, question, table_name)
            if not exact_sql:
                continue
            rows, _ = execute_sql(conn, exact_sql)
            if rows and _rows_have_signal(rows):
                exact_lookup_hit = (sheet_name_candidate, exact_sql, rows)
                break
        if exact_lookup_hit is not None:
            selected_sheet, exact_sql, rows = exact_lookup_hit
            result["success"] = True
            result["sql_generated"] = exact_sql
            result["result_rows"] = rows
            result["result_count"] = len(rows)
            result["selected_sheet"] = selected_sheet
            result["answer_german"] = str(next(iter(rows[0].values())))
            return result

        if not validation_force_generated_sql:
            aggregation_intent = _query_has_aggregation_intent(question_tokens)
            total_intent = _query_has_total_intent(question_tokens)
            canonical_hit = None
            if not aggregation_intent or total_intent:
                canonical_hit = _query_canonical_facts(conn, question, fingerprints, ranked_candidates)
            if canonical_hit is None:
                if total_intent:
                    canonical_hit = _query_canonical_facts(
                        conn,
                        "",
                        fingerprints,
                        ranked_candidates,
                        force_aggregation_guard=True,
                    )
            if canonical_hit:
                result["success"] = True
                result["sql_generated"] = canonical_hit["sql"]
                result["result_rows"] = canonical_hit["rows"]
                result["result_count"] = len(canonical_hit["rows"])
                result["selected_sheet"] = canonical_hit["selected_sheet"]
                result["answer_german"] = _render_answer_from_rows(question, canonical_hit["rows"])
                log_runtime_event(
                    "text_to_sql",
                    "query_resolution",
                    "cpu_plus_ollama_local",
                    {
                        "path": "canonical_facts",
                        "selected_sheet": result["selected_sheet"],
                        "result_count": result["result_count"],
                    },
                )
                _record_query_trace_safe(
                    conn,
                    file_path=fingerprints[0].get("file_path", ""),
                    file_name=fingerprints[0].get("file_name", file_label),
                    question=question,
                    source_mode="canonical_facts",
                    selected_sheet=result["selected_sheet"] or "",
                    result_count=result["result_count"],
                    sql_preview=result["sql_generated"] or "",
                    rows=result["result_rows"],
                )
                _promote_query_learning_safe(
                    conn,
                    file_path=fingerprints[0].get("file_path", ""),
                    selected_sheet=result["selected_sheet"] or "",
                    fingerprints=fingerprints,
                    rows=result["result_rows"],
                )
                return result

        all_sql: list[str] = []
        winning_rows: list[dict] = []

        for candidate in ranked_candidates:
            fingerprint = candidate["fingerprint"]
            sheet_name_candidate = fingerprint["sheet_name"]

            try:
                schema_context = get_schema_context(conn, fingerprint)
                table_name = resolve_table_name(conn, fingerprint)
                log_runtime_event(
                    "text_to_sql",
                    "sql_generation",
                    "ollama_local",
                    {
                        "model": get_ollama_model(),
                        "sheet_name": sheet_name_candidate,
                    },
                )
                raw_sql = get_sql_llm().invoke(
                    SQL_GENERATION_PROMPT.format(
                        question=question,
                        schema_context=schema_context,
                    )
                )
                sql = _clean_sql_response(raw_sql)
                aggregation_intent = _query_has_aggregation_intent(_meaningful_query_tokens(question))
                if aggregation_intent:
                    table_has_is_total = _table_has_column(conn, table_name, "is_total")
                    table_has_is_subtotal = _table_has_column(conn, table_name, "is_subtotal")
                    table_has_total_kind = _table_has_column(conn, table_name, "total_kind")
                    if not table_has_is_total or not (table_has_is_subtotal or table_has_total_kind):
                        flat_sql = _build_flat_table_aggregation_sql(conn, sql, table_name)
                        if flat_sql is None:
                            flat_sql = _build_question_derived_aggregation_sql(
                                conn, question, table_name
                            )
                            if flat_sql is not None:
                                logger.info(
                                    "Aggregation SQL fuer Blatt '%s' deterministisch aus der "
                                    "Frage abgeleitet (LLM-SQL verworfen: %s)",
                                    sheet_name_candidate,
                                    sql[:300],
                                )
                        else:
                            logger.info(
                                "Aggregation SQL fuer flache Tabelle '%s' ohne Total-Metadaten erlaubt.",
                                sheet_name_candidate,
                            )
                        if flat_sql is None:
                            logger.warning(
                                "Aggregation SQL blocked fuer Blatt '%s': fehlende Total-Metadaten "
                                "(verworfenes SQL: %s)",
                                sheet_name_candidate,
                                sql[:300],
                            )
                            result["error"] = (
                                "Aggregationsabfragen ohne Total-Metadaten brauchen eine "
                                "eindeutig erkannte numerische SUM/COUNT-Spalte."
                            )
                            continue
                        sql = flat_sql
                    else:
                        sql = _inject_aggregation_total_filter(
                            sql,
                            subtotal_guard_sql=(
                                "COALESCE(is_subtotal, 0) = 0"
                                if table_has_is_subtotal
                                else "COALESCE(total_kind, '') != 'subtotal'"
                            ),
                        )
            except Exception as exc:
                logger.error("SQL-Generierung fehlgeschlagen fuer Blatt '%s': %s", sheet_name_candidate, exc)
                result["error"] = f"SQL-Generierung fehlgeschlagen: {exc}"
                continue

            all_sql.append(sql)
            logger.info("Generiertes SQL fuer '%s': %s", sheet_name_candidate, sql)

            allowed_tables = {table_name}
            if not validate_sql(sql, allowed_tables):
                result["error"] = "Generiertes SQL ist nicht gueltig oder enthaelt verbotene Operationen."
                continue

            try:
                rows, _ = execute_sql(conn, sql)
            except sqlite3.OperationalError as exc:
                logger.error("SQL-Ausfuehrungsfehler in '%s': %s", sheet_name_candidate, exc)
                result["error"] = f"SQL-Ausfuehrungsfehler: {exc}"
                continue

            logger.info("SQL-Ergebnis: %s Zeilen aus '%s'", len(rows), sheet_name_candidate)
            if rows and _rows_have_signal(rows):
                winning_rows = rows
                result["selected_sheet"] = sheet_name_candidate
                result["sql_generated"] = sql
                break
            if rows:
                logger.info(
                    "SQL-Ergebnis aus '%s' enthaelt nur leere Werte - naechster Kandidat wird versucht.",
                    sheet_name_candidate,
                )

        if result["sql_generated"] is None and all_sql:
            result["sql_generated"] = " ; ".join(all_sql)

        if not winning_rows:
            result["success"] = not bool(result["error"])
            return result

        result["result_rows"] = winning_rows
        result["result_count"] = len(winning_rows)
        result["answer_german"] = _render_answer_from_rows(question, winning_rows)
        generated_sql_source_cell_refs = _resolve_generated_sql_source_cell_refs(
            conn,
            file_path=fingerprints[0].get("file_path", ""),
            sheet_name=result["selected_sheet"] or "",
            sql=result["sql_generated"] or "",
        )
        if generated_sql_source_cell_refs and winning_rows:
            winning_rows[0]["source_cell_ref"] = generated_sql_source_cell_refs[0]
            winning_rows[0]["source_cell_refs"] = generated_sql_source_cell_refs
        log_runtime_event(
            "text_to_sql",
            "query_resolution",
            "cpu_plus_ollama_local",
            {
                "path": "generated_sql",
                "selected_sheet": result["selected_sheet"],
                "result_count": result["result_count"],
            },
        )
        _record_query_trace_safe(
            conn,
            file_path=fingerprints[0].get("file_path", ""),
            file_name=fingerprints[0].get("file_name", file_label),
            question=question,
            source_mode="generated_sql",
            selected_sheet=result["selected_sheet"] or "",
            result_count=result["result_count"],
            sql_preview=result["sql_generated"] or "",
            rows=winning_rows,
        )
        _promote_query_learning_safe(
            conn,
            file_path=fingerprints[0].get("file_path", ""),
            selected_sheet=result["selected_sheet"] or "",
            fingerprints=fingerprints,
            rows=winning_rows,
        )

        result["success"] = True
        return result
    except Exception as exc:
        result["error"] = f"Unerwarteter Fehler: {exc}"
        logger.error("Unerwarteter Fehler in query_excel_data: %s", exc)
        return result
    finally:
        conn.close()


def main() -> None:
    """CLI entry point for quick testing."""
    if len(sys.argv) < 3:
        print("Verwendung: python text_to_sql.py <Frage> <Dateiname> [Blattname]")
        print('Beispiel: python text_to_sql.py "Was ist der Gewinn 2023?" datei.xlsx')
        sys.exit(1)

    question = sys.argv[1]
    file_name = sys.argv[2]
    sheet_name = sys.argv[3] if len(sys.argv) > 3 else None

    result = query_excel_data(question, file_name, sheet_name)
    print(f"Erfolg:    {result['success']}")
    print(f"SQL:       {result['sql_generated']}")
    print(f"Kandidaten:{result['candidate_sheets']}")
    print(f"Versuche:  {result['attempted_sheets']}")
    print(f"Gewaehlt:  {result['selected_sheet']}")
    print(f"Zeilen:    {result['result_count']}")
    print(f"Antwort:   {result['answer_german']}")
    if result["error"]:
        print(f"Fehler:    {result['error']}")


if __name__ == "__main__":
    main()
