"""
agent.py — Module 5 of LocalKI Excel Intelligence System

Orchestrates all four pipelines. Single entry point: ask().
Handles routing, fallback (SQL → RAG), hybrid mode (SQL + RAG),
and cell reference extraction for formula queries.

GUI never calls pipelines directly — everything goes through ask().

No cloud. No internet. All user-facing messages in German.

Usage:
    python agent.py "Was ist der Gewinn 2023?" datei.xlsx
    python agent.py "Was berechnet Zelle D14?" datei.xlsx
"""

import json
import logging
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any, Optional

try:
    import chromadb
except ModuleNotFoundError:
    chromadb = None
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

from langchain_core.prompts import PromptTemplate
from langchain_community.llms import Ollama

from app.core.ollama_guard import langchain_llm
from sentence_transformers import CrossEncoder

from .engine_config import (
    get_chroma_persist_dir,
    get_engine_db_path,
    TorchRuntimeReadinessError,
    get_chroma_collection_name,
    get_num_ctx,
    get_ollama_model,
    get_ollama_url,
    get_preferred_torch_device,
    get_reranker_model as get_config_reranker_model,
    require_local_transformer_runtime,
)
from .embeddings_bge import embed_texts_locally
from .classifier import classify_query
from .runtime_observability import log_runtime_event
from .query import (
    load_schema_fingerprint,
    load_sheet_formula_status,
    query_excel_data,
    rank_sheet_candidates,
    resolve_table_name,
)
from .formulas import explain_cell

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CHROMA_COLLECTION_BASE = "localki_tax_docs"

RERANKER_MODEL_NAME = os.getenv("LOCALKI_RERANKER_MODEL", "").strip() or get_config_reranker_model()

RETRIEVAL_TOP_K = 20       # initial ChromaDB retrieval
RERANKER_TOP_N = 5         # after reranking
RERANKER_THRESHOLD = 0.3   # minimum reranker score to keep a chunk
RAG_CONTEXT_MAX_CHARS = 6000

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("agent")


def _get_analyst_rag_context_max_chars_override() -> Optional[int]:
    """Return an optional analyst-only prompt-budget override for testing."""
    override = os.getenv("LOCALKI_ANALYST_RAG_CONTEXT_MAX_CHARS", "").strip()
    if override:
        try:
            return max(1200, int(override))
        except ValueError:
            logger.warning(
                "Ungueltiger LOCALKI_ANALYST_RAG_CONTEXT_MAX_CHARS Override: %s",
                override,
            )
    return None


def _get_rag_context_max_chars() -> int:
    """Return the active analyst prompt budget."""
    return _get_analyst_rag_context_max_chars_override() or RAG_CONTEXT_MAX_CHARS


# ---------------------------------------------------------------------------
# Lazy-loaded model singletons
# ---------------------------------------------------------------------------

_reranker_model: Optional[CrossEncoder] = None
_reranker_model_lock = threading.Lock()
_synthesis_llms: dict[tuple[str, str, float, int], Ollama] = {}
_synthesis_llms_lock = threading.Lock()
_chroma_collections: dict[str, Any] = {}
_chroma_collections_lock = threading.Lock()
_sqlite_sample_llm: Optional[Ollama] = None
_sqlite_sample_llm_lock = threading.Lock()


def _resolve_local_model_path(model_reference: str, label: str) -> str:
    """Resolve a configured local model directory or cached model identifier."""
    if not model_reference:
        raise FileNotFoundError(f"Kein lokaler Pfad für das {label} konfiguriert.")

    candidate = Path(model_reference).expanduser()
    if candidate.exists():
        return str(candidate.resolve())

    return model_reference


def get_reranker_model() -> CrossEncoder:
    """Lazy-load bge-reranker-v2-m3 in offline mode."""
    global _reranker_model
    if _reranker_model is None:
        with _reranker_model_lock:
            if _reranker_model is None:
                model_path = _resolve_local_model_path(
                    RERANKER_MODEL_NAME,
                    "Reranker-Modell",
                )
                try:
                    runtime_status = require_local_transformer_runtime("reranker")
                except TorchRuntimeReadinessError as exc:
                    log_runtime_event(
                        "agent",
                        "reranker_runtime_readiness",
                        str(exc.status.get("status", "not_ready")),
                        exc.status,
                        once_key="agent_reranker_runtime_readiness_failure",
                    )
                    raise
                device = str(runtime_status.get("device") or get_preferred_torch_device())
                logger.info("Lade lokales Reranker-Modell auf Gerät: %s", device)
                _reranker_model = CrossEncoder(
                    model_path,
                    local_files_only=True,
                    device=device,
                )
                actual_device = _get_reranker_execution_device(_reranker_model)
                log_runtime_event(
                    "agent",
                    "reranker_model_load",
                    "gpu_cuda" if actual_device.startswith("cuda") else "cpu_only",
                    {
                        "model_path": model_path,
                        "device": actual_device,
                        "requested_device": device,
                        "runtime_status": runtime_status,
                    },
                    once_key=f"agent_reranker::{model_path}::{device}",
                )
    return _reranker_model


def _get_reranker_execution_device(reranker: CrossEncoder) -> str:
    """Return the actual device of the loaded CrossEncoder model."""
    target_device = getattr(reranker, "device", None)
    if target_device:
        return str(target_device)

    target_device = getattr(reranker, "_target_device", None)
    if target_device:
        return str(target_device)

    model = getattr(reranker, "model", None)
    if model is not None:
        model_device = getattr(model, "device", None)
        if model_device:
            return str(model_device)
        try:
            first_parameter = next(model.parameters())
            return str(first_parameter.device)
        except (StopIteration, TypeError, AttributeError):
            pass

    return "unknown"


def _tokenize_for_match(text: str) -> set[str]:
    """Tokenize text into lowercase words for simple offline scoring."""
    return set(re.findall(r"[A-Za-z0-9ÄÖÜäöüß]+", str(text).lower()))


def _fallback_rerank_chunks(
    question: str,
    chunks: list[dict],
    top_n: int = RERANKER_TOP_N,
) -> list[dict]:
    """Fallback reranking using lexical overlap only."""
    question_tokens = _tokenize_for_match(question)

    for chunk in chunks:
        chunk_tokens = _tokenize_for_match(chunk.get("text", ""))
        overlap = len(question_tokens & chunk_tokens) / max(1, len(question_tokens))

        try:
            distance = float(chunk.get("distance", 1.0))
        except (TypeError, ValueError):
            distance = 1.0

        distance_bonus = max(0.0, 1.0 - distance)
        chunk["rerank_score"] = overlap + (distance_bonus * 0.1)

    ranked = sorted(chunks, key=lambda item: item["rerank_score"], reverse=True)
    filtered = [chunk for chunk in ranked if chunk["rerank_score"] > 0][:top_n]

    if not filtered:
        filtered = ranked[:top_n]

    logger.info(
        f"Fallback-Reranking: {len(chunks)} → {len(filtered)} Chunks "
        f"(rein lokale Textheuristik)"
    )
    return filtered


def _coerce_confidence(value: Any) -> Optional[float]:
    """Convert confidence-like values to float when possible."""
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_flagged_row(row: dict) -> bool:
    """Return True when a canonical fact row is explicitly flagged."""
    flagged = row.get("flagged", 0)
    if isinstance(flagged, str):
        return flagged.strip().casefold() not in {"", "0", "false", "none"}
    return bool(flagged)


def _extract_result_value(rows: list[dict]) -> Any:
    """Extract a representative value for ambiguity payloads."""
    preferred_keys = ("value_numeric", "value", "sum_value", "total_value", "result_value", "value_text")
    for row in rows:
        for key in preferred_keys:
            value = row.get(key)
            if value not in (None, ""):
                return value
    return None


def _build_numeric_ambiguity_response(sql_result: dict) -> Optional[dict]:
    """Return a structured ambiguity response for low-confidence canonical facts."""
    rows = sql_result.get("result_rows") or []
    if not rows:
        return None

    gated_rows = []
    for row in rows:
        confidence = _coerce_confidence(row.get("confidence"))
        flagged = _is_flagged_row(row)
        if flagged or confidence is None or confidence < 0.55:
            sheet_name = str(row.get("sheet_name", "") or "").strip()
            source_cell_ref = str(row.get("source_cell_ref", "") or "").strip()
            source_ref = (
                f"{sheet_name}!{source_cell_ref}"
                if sheet_name and source_cell_ref
                else source_cell_ref or sheet_name
            )
            gated_rows.append(
                {
                    "source_cell_ref": source_cell_ref,
                    "source_ref": source_ref,
                    "confidence": confidence,
                    "flagged": flagged,
                    "flag_reason": str(row.get("flag_reason", "") or "").strip(),
                }
            )

    if not gated_rows:
        return None

    source_cell_refs = [
        row["source_cell_ref"]
        for row in gated_rows
        if row["source_cell_ref"]
    ]
    source_refs = [
        row["source_ref"]
        for row in gated_rows
        if row["source_ref"]
    ]
    confidence_values = [
        row["confidence"]
        for row in gated_rows
        if row["confidence"] is not None
    ]
    flag_reason = next((row["flag_reason"] for row in gated_rows if row["flag_reason"]), "")
    missing_confidence = any(row["confidence"] is None for row in gated_rows)
    reason = (
        "Markierter Fakt"
        if any(row["flagged"] for row in gated_rows)
        else "Konfidenz fehlt"
        if missing_confidence
        else "Ergebnis unsicher"
    )
    confidence_label = "fehlend" if not confidence_values else f"{min(confidence_values):.2f}"
    source_label = ", ".join(source_refs) if source_refs else "keine Quellzelle"
    action = "Bitte Quellzelle im Workbook pruefen"
    value_found = _extract_result_value(rows)
    message = (
        f"{reason} (Konfidenz: {confidence_label}; Quelle: {source_label}). "
        f"{action}."
    )
    if flag_reason:
        message += f" Grund: {flag_reason}."
    return {
        "message": message,
        "value_found": value_found,
        "source_cell": ", ".join(source_cell_refs) if source_cell_refs else None,
        "confidence": min(confidence_values) if confidence_values else None,
        "reason": reason,
        "action": action,
        "value": value_found,
        "source_cell_refs": source_cell_refs,
        "source_refs": source_refs,
        "flag_reason": flag_reason or None,
    }


CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _summarize_cell_refs(cell_refs: list[str]) -> str:
    """Return a compact cell reference summary for answer provenance."""
    refs = [str(ref or "").strip() for ref in cell_refs if str(ref or "").strip()]
    if not refs:
        return ""

    parsed = []
    for ref in refs:
        match = CELL_REF_RE.match(ref)
        if match is None:
            return refs[0] if len(refs) == 1 else f"{refs[0]} (+{len(refs) - 1} weitere)"
        parsed.append((match.group(1), int(match.group(2))))

    columns = {column for column, _ in parsed}
    rows = sorted(row for _, row in parsed)
    if len(columns) == 1 and rows == list(range(rows[0], rows[-1] + 1)):
        column = parsed[0][0]
        return f"{column}{rows[0]}:{column}{rows[-1]}" if len(rows) > 1 else refs[0]
    return refs[0] if len(refs) == 1 else f"{refs[0]} (+{len(refs) - 1} weitere)"


def _append_numeric_provenance(answer: str, sql_result: dict) -> str:
    """Append confidence and source provenance to deterministic numeric answers."""
    rows = sql_result.get("result_rows") or []
    if not rows:
        return answer

    confidence_values = [
        _coerce_confidence(row.get("confidence"))
        for row in rows
        if _coerce_confidence(row.get("confidence")) is not None
    ]
    confidence_label = (
        f"{min(confidence_values):.2f}"
        if confidence_values
        else "fehlend"
    )

    first_row = rows[0]
    sheet_name = str(first_row.get("sheet_name") or sql_result.get("selected_sheet") or "").strip()
    source_refs = first_row.get("source_refs") or []
    source_cell_refs = first_row.get("source_cell_refs") or []
    if isinstance(source_refs, str):
        source_refs = [source_refs]
    if isinstance(source_cell_refs, str):
        source_cell_refs = [source_cell_refs]

    source_label = ", ".join(str(ref) for ref in source_refs if str(ref).strip())
    if not source_label:
        cell_summary = _summarize_cell_refs(source_cell_refs)
        if cell_summary:
            source_label = f"{sheet_name}!{cell_summary}" if sheet_name else cell_summary
    if not source_label:
        source_cell_ref = str(first_row.get("source_cell_ref", "") or "").strip()
        if source_cell_ref:
            source_label = f"{sheet_name}!{source_cell_ref}" if sheet_name else source_cell_ref
    if not source_label and sheet_name:
        source_label = sheet_name

    suffix = f"Konfidenz: {confidence_label}."
    if source_label:
        suffix = f"Quelle: {source_label}. {suffix}"
    if suffix in answer:
        return answer
    return f"{answer}\n{suffix}"


def _single_scalar_sql_answer(sql_result: dict) -> Optional[str]:
    """Return a raw scalar string for single-cell generated SQL lookups."""
    rows = sql_result.get("result_rows") or []
    if sql_result.get("result_count") != 1 or len(rows) != 1 or len(rows[0]) != 1:
        return None
    if "workbook_canonical_facts" in str(sql_result.get("sql_generated") or ""):
        return None
    value = next(iter(rows[0].values()))
    if value is None:
        return None
    return str(value)


def _single_canonical_numeric_answer(sql_result: dict) -> Optional[str]:
    """Return raw numeric value for one exact canonical lookup hit."""
    rows = sql_result.get("result_rows") or []
    if sql_result.get("result_count") != 1 or len(rows) != 1:
        return None
    if "workbook_canonical_facts" not in str(sql_result.get("sql_generated") or ""):
        return None
    value = rows[0].get("value_numeric")
    if value is None:
        return None
    return str(value)


# ---------------------------------------------------------------------------
# LLM for RAG synthesis
# ---------------------------------------------------------------------------

def get_synthesis_llm() -> Ollama:
    """Ollama for RAG synthesis — temperature 0.1."""
    key = (get_ollama_url(), get_ollama_model(), 0.1, 1024, get_num_ctx())
    llm = _synthesis_llms.get(key)
    if llm is None:
        with _synthesis_llms_lock:
            llm = _synthesis_llms.get(key)
            if llm is None:
                llm = langchain_llm(
                    base_url=key[0],
                    model=key[1],
                    temperature=key[2],
                    num_predict=key[3],
                    num_ctx=key[4],
                )
                _synthesis_llms[key] = llm
                log_runtime_event(
                    "agent",
                    "synthesis_llm_init",
                    "ollama_local",
                    {
                        "url": key[0],
                        "model": key[1],
                        "temperature": key[2],
                        "num_predict": key[3],
                        "num_ctx": key[4],
                    },
                    once_key=f"agent_synth::{key[0]}::{key[1]}::{key[2]}::{key[3]}::{key[4]}",
                )
    return llm


def get_sqlite_sample_llm() -> Ollama:
    """Short one-shot Ollama call for SQLite sample fallback."""
    global _sqlite_sample_llm
    if _sqlite_sample_llm is None:
        with _sqlite_sample_llm_lock:
            if _sqlite_sample_llm is None:
                _sqlite_sample_llm = langchain_llm(
                    base_url=get_ollama_url(),
                    model=get_ollama_model(),
                    temperature=0.1,
                    num_predict=256,
                    num_ctx=get_num_ctx(),
                )
    return _sqlite_sample_llm


RAG_SYNTHESIS_PROMPT = PromptTemplate(
    input_variables=["question", "context_chunks", "sql_context"],
    template=(
        "Du bist ein praeziser Assistent fuer deutsche Steuerberater.\n"
        "Beantworte die Frage ausschliesslich auf Basis der bereitgestellten "
        "Dokumentenauszuege.\n"
        "Wenn die Information nicht vorhanden ist, antworte:\n"
        "'Keine Information im Dokument gefunden.'\n"
        "Keine Spekulationen. Keine externen Informationen.\n\n"
        "Frage: {question}\n\n"
        "Dokumentenauszüge:\n{context_chunks}\n\n"
        "{sql_context}"
        "Antwort auf Deutsch:"
    ),
)


SQLITE_SAMPLE_RAG_PROMPT = PromptTemplate(
    input_variables=["question", "sheet_name", "sample_rows"],
    template=(
        "Du bist ein praeziser Assistent fuer deutsche Steuerberater.\n"
        "Beantworte die Frage ausschliesslich auf Basis dieser SQLite-Stichprobe "
        "aus dem Arbeitsblatt.\n"
        "Sichtbare Ueberschriften, Abschnittstitel und Zeilenbeschriftungen zaehlen "
        "als Information. Wenn die Stichprobe ein Issues- oder Schedule-Issues-Blatt "
        "zeigt, beschreibe genau diese sichtbaren Inhalte.\n"
        "Wenn die Information nicht vorhanden ist, antworte exakt: "
        "'Keine Information im Dokument gefunden.'\n"
        "Keine Spekulationen. Keine externen Informationen.\n\n"
        "Frage: {question}\n\n"
        "Arbeitsblatt: {sheet_name}\n"
        "SQLite-Stichprobe:\n{sample_rows}\n\n"
        "Antwort auf Deutsch:"
    ),
)


def _is_refusal_or_empty_answer(answer: str) -> bool:
    text = str(answer or "").strip()
    return "Keine Information" in text or len(text) < 20


def _format_sqlite_sample_rows(rows: list[dict], max_chars: int = 4000) -> str:
    lines = []
    for index, row in enumerate(rows, 1):
        values = []
        for key, value in row.items():
            if value is None or str(value).strip() == "":
                continue
            value_text = str(value).replace("\n", " ").strip()
            if len(value_text) > 120:
                value_text = value_text[:117].rstrip() + "..."
            values.append(f"{key}: {value_text}")
        if values:
            lines.append(f"Zeile {index}: " + "; ".join(values))
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n[gekuerzt]"
    return text


def _preferred_sheet_names_from_question(question: str, fingerprints: list[dict]) -> list[str]:
    question_tokens = set(re.findall(r"[A-Za-z0-9_]+", question.casefold()))
    preferred = []
    for fingerprint in fingerprints:
        sheet_name = str(fingerprint.get("sheet_name", "") or "")
        sheet_tokens = set(re.findall(r"[A-Za-z0-9_]+", sheet_name.casefold()))
        if question_tokens & sheet_tokens:
            preferred.append(sheet_name)
    return preferred


def _run_sqlite_sample_rag_fallback(question: str, file_reference: str) -> Optional[str]:
    """RAG refusal fallback: answer once from a ranked SQLite row sample."""
    db_path = get_engine_db_path()
    if not db_path.exists():
        return None

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        fingerprints = load_schema_fingerprint(conn, file_reference)
        preferred_sheets = _preferred_sheet_names_from_question(question, fingerprints)
        ranked = rank_sheet_candidates(
            question,
            fingerprints,
            preferred_sheet_names=preferred_sheets or None,
            top_k=1,
            db_path=str(db_path),
        )
        if not ranked:
            return None

        fingerprint = ranked[0]["fingerprint"]
        sheet_name = ranked[0]["sheet_name"]
        table_name = resolve_table_name(conn, fingerprint)
        cursor = conn.execute(f'SELECT * FROM "{table_name}" LIMIT 20')
        columns = [desc[0] for desc in cursor.description]
        rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        if not rows:
            return None

        sample_rows = _format_sqlite_sample_rows(rows)
        if not sample_rows:
            return None
    except Exception as exc:
        logger.warning("RAG SQLite fallback fehlgeschlagen: %s", exc)
        return None
    finally:
        conn.close()

    try:
        llm = get_sqlite_sample_llm()
        prompt = SQLITE_SAMPLE_RAG_PROMPT.format(
            question=question,
            sheet_name=sheet_name,
            sample_rows=sample_rows,
        )
        answer = llm.invoke(prompt).strip()
    except Exception as exc:
        logger.warning("RAG SQLite fallback Ollama fehlgeschlagen: %s", exc)
        return None

    if _is_refusal_or_empty_answer(answer):
        return None
    return f"{answer}\n\nQuelle: SQLite-Stichprobe ({sheet_name})"


# ---------------------------------------------------------------------------
# ChromaDB retrieval
# ---------------------------------------------------------------------------

def get_chroma_collection() -> Any:
    """Get the ChromaDB collection."""
    if chromadb is None:
        raise RuntimeError(
            "ChromaDB ist nicht installiert. Narrative Suche ist nicht verfuegbar; "
            "numerische Antworten duerfen nicht auf RAG ausweichen."
        )
    collection_name = get_chroma_collection_name(CHROMA_COLLECTION_BASE)
    collection = _chroma_collections.get(collection_name)
    if collection is None:
        with _chroma_collections_lock:
            collection = _chroma_collections.get(collection_name)
            if collection is None:
                client = chromadb.PersistentClient(path=str(get_chroma_persist_dir()))
                collection = client.get_or_create_collection(
                    name=collection_name,
                )
                _chroma_collections[collection_name] = collection
    return collection


def _looks_like_path(file_reference: str) -> bool:
    """Return True when a file reference looks like a filesystem path."""
    return bool(re.search(r"[\\/]", file_reference)) or Path(file_reference).is_absolute()


def _build_chroma_filters(file_reference: str) -> list[dict]:
    """Build ordered Chroma metadata filters, preferring full file paths."""
    filters: list[dict] = []

    if _looks_like_path(file_reference):
        resolved_path = str(Path(file_reference).expanduser().resolve())
        filters.append({"file_path": resolved_path})
        filters.append({"file_name": Path(resolved_path).name})
    else:
        filters.append({"file_name": Path(file_reference).name})

    unique_filters: list[dict] = []
    seen: set[str] = set()
    for item in filters:
        key = json.dumps(item, sort_keys=True)
        if key not in seen:
            unique_filters.append(item)
            seen.add(key)
    return unique_filters


def retrieve_chunks(
    question: str,
    file_reference: str,
    top_k: int = RETRIEVAL_TOP_K,
) -> list[dict]:
    """
    Retrieve top-K chunks from ChromaDB filtered by file path or basename.
    Returns list of {text, metadata, distance} dicts.
    """
    collection = get_chroma_collection()
    log_runtime_event(
        "agent",
        "chroma_retrieval",
        "gpu_cuda",
        {
            "top_k": top_k,
            "file_reference": str(file_reference),
        },
    )

    results = None
    last_error: Exception | None = None
    query_embeddings = embed_texts_locally([question])

    for where in _build_chroma_filters(file_reference):
        try:
            candidate = collection.query(
                query_embeddings=query_embeddings,
                n_results=top_k,
                where=where,
            )
            if candidate and candidate.get("documents") and candidate["documents"][0]:
                results = candidate
                break
        except Exception as e:
            last_error = e
            logger.warning(f"ChromaDB-Abfrage mit Filter {where} fehlgeschlagen: {e}")

    if results is None:
        if last_error is not None:
            logger.warning("ChromaDB-Abfrage mit Dateifilter ergab keine nutzbaren Treffer.")
        return []

    chunks = []
    if results and results["documents"] and results["documents"][0]:
        docs = results["documents"][0]
        metas = results["metadatas"][0] if results["metadatas"] else [{}] * len(docs)
        distances = results["distances"][0] if results["distances"] else [0.0] * len(docs)

        for doc, meta, dist in zip(docs, metas, distances):
            chunks.append({
                "text": doc,
                "metadata": meta,
                "distance": dist,
            })

    logger.info(f"ChromaDB: {len(chunks)} Chunks abgerufen für '{file_reference}'")
    return chunks


# ---------------------------------------------------------------------------
# Reranking
# ---------------------------------------------------------------------------

def rerank_chunks(
    question: str,
    chunks: list[dict],
    top_n: int = RERANKER_TOP_N,
    threshold: float = RERANKER_THRESHOLD,
) -> list[dict]:
    """
    Rerank chunks using bge-reranker-v2-m3.
    Returns top-N chunks that pass the threshold.
    """
    if not chunks:
        return []

    try:
        reranker = get_reranker_model()
    except Exception as e:
        logger.warning(
            f"Lokales Reranker-Modell nicht verfügbar: {e}. "
            "Es wird eine rein lokale Textheuristik verwendet."
        )
        log_runtime_event(
            "agent",
            "rerank_chunks",
            "cpu_only",
            {
                "mode": "lexical_fallback",
                "chunk_count": len(chunks),
                "reason": str(e),
            },
        )
        return _fallback_rerank_chunks(question, chunks, top_n=top_n)

    # Prepare pairs for reranker
    pairs = [(question, chunk["text"]) for chunk in chunks]
    device = _get_reranker_execution_device(reranker)
    log_runtime_event(
        "agent",
        "rerank_chunks",
        "gpu_cuda" if device.startswith("cuda") else "cpu_only",
        {
            "mode": "cross_encoder",
            "chunk_count": len(chunks),
            "device": device,
        },
    )

    # Score
    scores = reranker.predict(pairs)

    # Attach scores and sort
    for chunk, score in zip(chunks, scores):
        chunk["rerank_score"] = float(score)

    ranked = sorted(chunks, key=lambda x: x["rerank_score"], reverse=True)

    # Filter by threshold and take top-N
    filtered = [c for c in ranked if c["rerank_score"] >= threshold][:top_n]

    logger.info(
        f"Reranking: {len(chunks)} → {len(filtered)} Chunks "
        f"(Schwelle: {threshold}, Top-N: {top_n})"
    )

    if filtered:
        logger.info(
            f"Beste Chunk-Scores: "
            + ", ".join(f"{c['rerank_score']:.3f}" for c in filtered[:3])
        )

    return filtered


# ---------------------------------------------------------------------------
# RAG synthesis pipeline
# ---------------------------------------------------------------------------

def run_rag_synthesis(
    question: str,
    file_reference: str,
    sql_result: Optional[dict] = None,
) -> tuple[str, int]:
    """
    Full RAG pipeline: retrieve → rerank → synthesize.

    Args:
        question:    German question.
        file_reference: Excel file path or file name for filtering.
        sql_result:  Optional SQL result dict to inject into context (hybrid mode).

    Returns:
        (german_answer, chunks_used_count)
    """
    # Step 1: Retrieve
    chunks = retrieve_chunks(question, file_reference)

    if not chunks:
        logger.warning("Keine Chunks aus ChromaDB abgerufen.")
        return "Keine Information im Dokument gefunden.", 0

    # Step 2: Rerank
    reranked = rerank_chunks(question, chunks)

    if not reranked:
        logger.warning("Keine Chunks haben den Reranking-Schwellenwert erreicht.")
        reranked = chunks[:RERANKER_TOP_N]

    # Step 3: Build context
    context_parts = []
    for i, chunk in enumerate(reranked, 1):
        meta = chunk.get("metadata", {})
        source = f"[{meta.get('sheet_name', '?')} — {meta.get('row_range', meta.get('section_label', '?'))}]"
        context_parts.append(f"Auszug {i} {source}:\n{chunk['text']}")

    context_text = "\n\n".join(context_parts)
    original_context_chars = len(context_text)
    analyst_context_override = _get_analyst_rag_context_max_chars_override()
    max_context_chars = analyst_context_override or RAG_CONTEXT_MAX_CHARS
    context_truncated = original_context_chars > max_context_chars
    if context_truncated:
        truncation_suffix = "\n[gekürzt]"
        available_chars = max(0, max_context_chars - len(truncation_suffix))
        context_text = context_text[:available_chars].rstrip() + truncation_suffix
    chunks_in_prompt = len(context_parts)
    truncation_mode = "raw_default" if context_truncated else "none"
    if context_truncated and analyst_context_override is not None:
        truncation_suffix = "\n[gekÃ¼rzt]"
        bounded_parts = []
        for part in context_parts:
            candidate_text = "\n\n".join(bounded_parts + [part]).rstrip()
            if len(candidate_text) + len(truncation_suffix) <= max_context_chars:
                bounded_parts.append(part)
            else:
                break
        if bounded_parts:
            context_text = "\n\n".join(bounded_parts).rstrip() + truncation_suffix
            chunks_in_prompt = len(bounded_parts)
            truncation_mode = "section_aware"
        else:
            chunks_in_prompt = 1
            truncation_mode = "raw_fallback"
    log_runtime_event(
        "agent",
        "rag_context_budget",
        "bounded" if context_truncated else "within_budget",
        {
            "question": question,
            "reranked_chunk_count": len(reranked),
            "chunks_in_prompt": chunks_in_prompt,
            "original_context_chars": original_context_chars,
            "bounded_context_chars": len(context_text),
            "max_context_chars": max_context_chars,
            "truncated": context_truncated,
            "truncation_mode": truncation_mode,
        },
    )

    # SQL context for hybrid mode
    sql_context = ""
    if sql_result and sql_result.get("success") and sql_result.get("result_rows"):
        sql_rows_text = json.dumps(
            sql_result["result_rows"][:10],
            ensure_ascii=False,
            default=str,
        )
        sql_context = (
            f"Zusätzliche SQL-Ergebnisse:\n{sql_rows_text}\n\n"
        )

    # Step 4: Synthesize
    try:
        llm = get_synthesis_llm()
        log_runtime_event(
            "agent",
            "rag_synthesis",
            "ollama_local",
            {
                "model": get_ollama_model(),
                "chunks_used": chunks_in_prompt,
                "hybrid_sql_context": bool(sql_result and sql_result.get("result_rows")),
                "context_chars": len(context_text),
            },
        )
        prompt = RAG_SYNTHESIS_PROMPT.format(
            question=question,
            context_chunks=context_text,
            sql_context=sql_context,
        )
        answer = llm.invoke(prompt).strip()
    except Exception as e:
        logger.error(f"RAG-Synthese fehlgeschlagen: {e}")
        answer = "Ich konnte keine Antwort in den Dokumenten finden."

    if _is_refusal_or_empty_answer(answer):
        logger.info("RAG fallback: versuche SQLite-Stichprobe nach leerer/refusaler Antwort.")
        sqlite_answer = _run_sqlite_sample_rag_fallback(question, file_reference)
        if sqlite_answer:
            answer = sqlite_answer

    return answer, chunks_in_prompt


# ---------------------------------------------------------------------------
# Cell reference extraction from German questions
# ---------------------------------------------------------------------------

# Patterns for extracting cell references from German questions
# "Zelle D14", "Zelle D14 in Blatt Bilanz", "Blatt 3 D14", "B7 im Blatt Ergebnis"
CELL_REF_PATTERNS = [
    # "Zelle D14 in Blatt Bilanz" / "Zelle D14 im Blatt Bilanz"
    re.compile(
        r"[Zz]elle\s+([A-Za-z]{1,3}\d{1,6})\s+(?:in|im|auf)\s+(?:Blatt|Sheet)\s+['\"]?(.+?)['\"]?(?:\s|$|\?|\.)",
        re.IGNORECASE,
    ),
    # "Blatt Bilanz Zelle D14" / "Blatt 3 Zelle D14"
    re.compile(
        r"(?:Blatt|Sheet)\s+['\"]?(.+?)['\"]?\s+(?:Zelle\s+)?([A-Za-z]{1,3}\d{1,6})",
        re.IGNORECASE,
    ),
    # "Zelle D14" (no sheet specified)
    re.compile(
        r"[Zz]elle\s+([A-Za-z]{1,3}\d{1,6})",
        re.IGNORECASE,
    ),
    # Bare cell reference like "D14", "B7" (common in casual German questions)
    re.compile(
        r"\b([A-Za-z]{1,3}\d{1,6})\b",
    ),
]


def _append_formula_status_warning(
    result: dict, sheet_name: str, status: str, reason_de: str
) -> None:
    """2.4: formula-dependent answers on non-COMPLETE sheets carry a warning.

    The formula explanation itself re-reads the workbook file, but the
    evidence store does not hold (all) formulas of the sheet - the user must
    see that formula-dependent statements can be incomplete.
    """
    if status == "COMPLETE":
        return
    label = "teilweise erfasst (PARTIAL)" if status == "PARTIAL" else "nicht erfasst (NOT_LOADED)"
    warning = (
        f"Warnung: Die Formeln des Blatts '{sheet_name}' sind im Evidenzspeicher "
        f"{label}. {reason_de}".strip()
    )
    result["answer"] = f"{result.get('answer') or ''}\n\n{warning}".strip()
    result["formula_status"] = status
    result["formula_status_reason"] = reason_de
    result["formula_status_sheet"] = sheet_name


def extract_cell_ref(question: str) -> tuple[Optional[str], Optional[str]]:
    """
    Extract (sheet_name, cell_ref) from a German question.
    Returns (None, None) if no cell reference found.
    """
    # Pattern 1: "Zelle D14 in Blatt X"
    match = CELL_REF_PATTERNS[0].search(question)
    if match:
        return match.group(2).strip(), match.group(1).upper()

    # Pattern 2: "Blatt X Zelle D14" — groups are swapped
    match = CELL_REF_PATTERNS[1].search(question)
    if match:
        return match.group(1).strip(), match.group(2).upper()

    # Pattern 3: "Zelle D14" (no sheet)
    match = CELL_REF_PATTERNS[2].search(question)
    if match:
        return None, match.group(1).upper()

    # Pattern 4: Bare cell ref — only if it looks like a real cell ref
    # (letter(s) + digits, common Excel pattern)
    match = CELL_REF_PATTERNS[3].search(question)
    if match:
        candidate = match.group(1)
        # Filter out common German words that match the pattern
        if candidate.upper() not in {"Q1", "Q2", "Q3", "Q4", "IT", "AG", "SE"}:
            col_part = re.match(r"[A-Za-z]+", candidate).group()
            if len(col_part) <= 3:  # Excel columns are max 3 letters
                return None, candidate.upper()

    return None, None


# ---------------------------------------------------------------------------
# Main ask() function
# ---------------------------------------------------------------------------

def ask(question: str, file_reference: str) -> dict:
    """
    Single entry point for all questions. Routes to the correct pipeline,
    handles fallback and hybrid mode.

    Args:
        question:   German-language question.
        file_reference: Path or name of the Excel file to query against.

    Returns:
        dict with keys:
            - answer: str (German, final answer)
            - route_used: str
            - fallback_used: bool
            - hybrid_mode: bool
            - sql_result: dict or None
            - rag_chunks_used: int
            - clarification_needed: bool
            - clarification_question: str or None
            - error: str or None
    """
    result = {
        "answer": None,
        "route_used": None,
        "fallback_used": False,
        "hybrid_mode": False,
        "sql_result": None,
        "ambiguity_response": None,
        "rag_chunks_used": 0,
        "clarification_needed": False,
        "clarification_question": None,
        "error": None,
    }

    # Guard: empty question
    if not question or not question.strip():
        result["answer"] = "Bitte stellen Sie eine Frage zu den geladenen Dokumenten."
        result["error"] = "Leere Frage erhalten."
        return result

    # Guard: no file specified
    if not file_reference or not file_reference.strip():
        result["answer"] = "Bitte laden Sie zuerst eine Excel-Datei."
        result["error"] = "Keine Datei angegeben."
        return result

    logger.info(f"Frage erhalten: '{question}' (Datei: {file_reference})")

    # Step 1: Classify the query
    try:
        classification = classify_query(question)
    except Exception as e:
        logger.error(f"Klassifikation fehlgeschlagen: {e}")
        result["error"] = f"Klassifikationsfehler: {e}"
        # Fall through to RAG as last resort
        classification = {
            "route": "RAG_SYNTHESIS",
            "confidence": 0.3,
            "has_numeric_element": False,
            "clarification_needed": False,
            "clarification_question": None,
        }

    route = classification["route"]
    confidence = classification.get("confidence", 0.5)
    has_numeric = classification.get("has_numeric_element", False)

    if route == "SHEET_NAVIGATION" and re.search(r"\b(rows?|zeilen?)\b", question, re.IGNORECASE):
        row_count_answer = _answer_sheet_row_count_question(file_reference)
        if row_count_answer:
            result["route_used"] = route
            result["answer"] = row_count_answer
            return result

    legacy_only_routes = {
        "WORKBOOK_OVERVIEW",
        "SHEET_NAVIGATION",
        "EXPLAIN_FIGURE",
        "DISCREPANCY",
        "PERIOD_COMPARISON",
    }
    if route in legacy_only_routes:
        if route in {"WORKBOOK_OVERVIEW", "SHEET_NAVIGATION"} and not has_numeric:
            result["route_used"] = "RAG_SYNTHESIS"
            rag_answer, chunks_used = run_rag_synthesis(question, file_reference)
            result["answer"] = rag_answer
            result["rag_chunks_used"] = chunks_used
            return result

        logger.warning(
            "Route %s wird im Legacy-Agent nicht mehr auf einen aelteren Pfad umgebogen.",
            route,
        )
        result["route_used"] = route
        result["answer"] = (
            "Ich kann diese Anfrage in diesem Pfad nicht verlaesslich beantworten, "
            "weil die Route nur ueber den evidenzgeprueften Analyst-Pfad unterstuetzt wird."
        )
        result["error"] = (
            f"Route {route} wird im Legacy-Agent nicht mehr auf einen aelteren Pfad remappt."
        )
        return result

    logger.info(
        f"Klassifikation: route={route}, confidence={confidence:.2f}, "
        f"numeric={has_numeric}"
    )

    # Step 2: If clarification needed, return immediately
    if classification.get("clarification_needed"):
        result["clarification_needed"] = True
        result["clarification_question"] = classification.get(
            "clarification_question",
            "Könnten Sie Ihre Frage bitte genauer formulieren?"
        )
        result["route_used"] = route
        result["answer"] = result["clarification_question"]
        logger.info(f"Rückfrage nötig: {result['clarification_question']}")
        return result

    result["route_used"] = route

    # Step 3: Route to pipeline
    # ----- SQL_LOOKUP or SQL_AGGREGATION -----
    if route in ("SQL_LOOKUP", "SQL_AGGREGATION"):
        logger.info(f"Route: SQL ({route})")

        sql_result = query_excel_data(question, file_reference)
        result["sql_result"] = sql_result

        if sql_result["success"] and sql_result["result_count"] > 0:
            scalar_answer = _single_scalar_sql_answer(sql_result)
            if scalar_answer is not None:
                result["answer"] = scalar_answer
                return result

            canonical_numeric_answer = _single_canonical_numeric_answer(sql_result)
            if canonical_numeric_answer is not None:
                result["answer"] = canonical_numeric_answer
                return result

            ambiguity_response = _build_numeric_ambiguity_response(sql_result)
            if ambiguity_response is not None:
                result["ambiguity_response"] = ambiguity_response
                result["answer"] = ambiguity_response["message"]
                return result

            result["answer"] = sql_result["answer_german"]
            result["answer"] = _append_numeric_provenance(result["answer"], sql_result)

            if route == "SQL_AGGREGATION" and has_numeric:
                logger.info("Numerische SQL-Antwort geliefert - kein RAG-Hybrid fuer Zahlen.")

        else:
            logger.info(
                "SQL-Ergebnis leer oder fehlgeschlagen — kein RAG-Fallback fuer numerische Route."
            )
            refusal_text = str(sql_result.get("refusal_answer_german") or "").strip()
            result["answer"] = refusal_text or (
                "Ich kann diese Frage nicht verlässlich beantworten, weil keine "
                "verifizierten kanonischen Fakten gefunden wurden. Bitte prüfen Sie "
                "das Workbook oder formulieren Sie die Frage genauer."
            )
            result["error"] = (
                sql_result.get("error")
                or "Keine verifizierten kanonischen Fakten fuer diese numerische Anfrage gefunden."
            )

    # ----- FORMULA_EXPLANATION -----
    elif route == "FORMULA_EXPLANATION":
        logger.info("Route: FORMULA_EXPLANATION")

        sheet_name, cell_ref = extract_cell_ref(question)
        logger.info(f"Extrahierte Referenz: Blatt='{sheet_name}', Zelle='{cell_ref}'")

        if cell_ref is None:
            # Could not extract cell reference — ask for clarification
            result["answer"] = (
                "Ich konnte keine Zellreferenz in Ihrer Frage finden. "
                "Bitte geben Sie die Zelle an, z.B. 'Was berechnet Zelle D14 in Blatt Bilanz?'"
            )
            result["clarification_needed"] = True
            result["clarification_question"] = result["answer"]
            return result

        # Need the actual file path — look it up from schema_store.db
        file_path = _resolve_file_path(file_reference)

        if file_path is None:
            display_name = Path(file_reference).name if _looks_like_path(file_reference) else file_reference
            result["answer"] = (
                f"Die Datei '{display_name}' wurde nicht gefunden. "
                f"Bitte stellen Sie sicher, dass die Datei importiert wurde."
            )
            result["error"] = f"Dateipfad nicht gefunden für: {display_name}"
            return result

        # If no sheet name extracted, use the first available sheet
        if sheet_name is None:
            sheet_name = _get_first_sheet(file_reference)
            if sheet_name is None:
                result["answer"] = (
                    "Ich konnte kein Blatt für diese Datei bestimmen. "
                    "Bitte nennen Sie den Blattnamen oder verwenden Sie den vollständigen Dateipfad."
                )
                result["error"] = "Kein Blatt für die angegebene Datei gefunden."
                return result

        # 2.4: check the persisted formula capture state of the sheet before
        # answering anything formula-dependent; non-COMPLETE states warn.
        formula_status, formula_status_reason = load_sheet_formula_status(
            file_reference, sheet_name
        )

        try:
            formula_result = explain_cell(file_path, sheet_name, cell_ref)
            result["answer"] = formula_result.get(
                "explanation_german",
                "Keine Erklärung verfügbar."
            )

            if formula_result.get("warning"):
                result["answer"] += f"\n\nHinweis: {formula_result['warning']}"

            _append_formula_status_warning(
                result, sheet_name, formula_status, formula_status_reason
            )

        except Exception as e:
            logger.error(f"Formel-Pipeline fehlgeschlagen: {e}")
            result["error"] = f"Formelfehler: {e}"
            result["answer"] = (
                "Ich kann diese Formel nicht verlaesslich erklaeren, weil die "
                "Formelanalyse fehlgeschlagen ist. Bitte pruefen Sie Blatt und Zelle im Workbook."
            )
            _append_formula_status_warning(
                result, sheet_name, formula_status, formula_status_reason
            )
            return result


    # ----- RAG_SYNTHESIS -----
    elif route == "RAG_SYNTHESIS":
        logger.info("Route: RAG_SYNTHESIS")

        if has_numeric:
            logger.info("Numerische Elemente in RAG-Route erkannt - SQL wird deterministisch erzwungen.")
            sql_result = query_excel_data(question, file_reference)
            result["sql_result"] = sql_result

            if sql_result["success"] and sql_result["result_count"] > 0:
                scalar_answer = _single_scalar_sql_answer(sql_result)
                if scalar_answer is not None:
                    result["route_used"] = "SQL_NUMERIC_GUARD"
                    result["answer"] = scalar_answer
                    return result

                canonical_numeric_answer = _single_canonical_numeric_answer(sql_result)
                if canonical_numeric_answer is not None:
                    result["route_used"] = "SQL_NUMERIC_GUARD"
                    result["answer"] = canonical_numeric_answer
                    return result

                ambiguity_response = _build_numeric_ambiguity_response(sql_result)
                if ambiguity_response is not None:
                    result["route_used"] = "SQL_NUMERIC_GUARD"
                    result["ambiguity_response"] = ambiguity_response
                    result["answer"] = ambiguity_response["message"]
                    return result

                result["route_used"] = "SQL_NUMERIC_GUARD"
                result["answer"] = sql_result["answer_german"]
                result["answer"] = _append_numeric_provenance(result["answer"], sql_result)
                return result

            logger.info(
                "SQL-Ergebnis leer oder fehlgeschlagen - kein RAG-Fallback fuer numerische RAG-Route."
            )
            result["route_used"] = "SQL_NUMERIC_GUARD"
            refusal_text = str(sql_result.get("refusal_answer_german") or "").strip()
            result["answer"] = refusal_text or (
                "Ich kann diese Frage nicht verlaesslich beantworten, weil keine "
                "verifizierten kanonischen Fakten gefunden wurden. Bitte pruefen Sie "
                "das Workbook oder formulieren Sie die Frage genauer."
            )
            result["error"] = (
                sql_result.get("error")
                or "Keine verifizierten kanonischen Fakten fuer diese numerische Anfrage gefunden."
            )
            return result

        sql_result_for_hybrid = None

        # Hybrid mode: RAG question with numeric elements → run SQL first
        if has_numeric:
            logger.info("Numerische Elemente erkannt — SQL wird zusätzlich ausgeführt.")
            result["hybrid_mode"] = True

            sql_result = query_excel_data(question, file_reference)
            result["sql_result"] = sql_result

            if sql_result["success"] and sql_result["result_count"] > 0:
                ambiguity_response = _build_numeric_ambiguity_response(sql_result)
                if ambiguity_response is not None:
                    result["ambiguity_response"] = ambiguity_response
                    result["answer"] = ambiguity_response["message"]
                    return result

                sql_result_for_hybrid = sql_result
                logger.info(
                    f"SQL-Ergebnis für Hybrid: {sql_result['result_count']} Zeilen"
                )

        rag_answer, chunks_used = run_rag_synthesis(
            question, file_reference, sql_result=sql_result_for_hybrid
        )
        result["answer"] = rag_answer
        result["rag_chunks_used"] = chunks_used

        if has_numeric and sql_result_for_hybrid:
            result["route_used"] = "HYBRID (RAG + SQL)"

    # ----- Unknown route (should not happen) -----
    else:
        result["answer"] = (
            "Ich kann diese Anfrage in diesem Pfad nicht verlaesslich beantworten, "
            "weil die erkannte Route hier nicht unterstuetzt wird."
        )
        result["error"] = f"Nicht unterstuetzte Route im Legacy-Agent: {route}"
        return result

    # Final safety: ensure answer is never None
    if result["answer"] is None:
        result["answer"] = "Ich konnte keine Antwort in den Dokumenten finden."

    logger.info(
        f"Antwort geliefert: route={result['route_used']}, "
        f"fallback={result['fallback_used']}, "
        f"hybrid={result['hybrid_mode']}, "
        f"chunks={result['rag_chunks_used']}"
    )

    return result


# ---------------------------------------------------------------------------
# Helper: resolve file path from schema_store.db
# ---------------------------------------------------------------------------

def _resolve_file_path(file_reference: str) -> Optional[str]:
    """Resolve a file reference to a full file path using schema_store.db when needed."""
    import sqlite3

    if _looks_like_path(file_reference):
        resolved_path = str(Path(file_reference).expanduser().resolve())
        return resolved_path if Path(resolved_path).exists() else None

    db_path = get_engine_db_path()
    if not db_path.exists():
        return None

    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.execute(
            "SELECT DISTINCT file_path FROM schema_fingerprints WHERE file_name = ? ORDER BY file_path",
            (file_reference,),
        )
        rows = cursor.fetchall()
        conn.close()
        if len(rows) == 1:
            return rows[0][0]
        if len(rows) > 1:
            logger.warning(
                f"Mehrere Dateien mit demselben Namen gefunden: '{file_reference}'. "
                f"Bitte den vollständigen Dateipfad verwenden."
            )
        return None
    except Exception:
        return None


def _answer_sheet_row_count_question(file_reference: str) -> Optional[str]:
    """Answer simple sheet row-count questions from schema fingerprints."""
    import sqlite3

    db_path = get_engine_db_path()
    if not db_path.exists():
        return None

    try:
        conn = sqlite3.connect(str(db_path))
        if _looks_like_path(file_reference):
            resolved_path = str(Path(file_reference).expanduser().resolve())
            rows = conn.execute(
                "SELECT sheet_name, row_count FROM schema_fingerprints WHERE file_path = ? ORDER BY id",
                (resolved_path,),
            ).fetchall()
        else:
            paths = conn.execute(
                "SELECT DISTINCT file_path FROM schema_fingerprints WHERE file_name = ? ORDER BY file_path",
                (file_reference,),
            ).fetchall()
            if len(paths) != 1:
                conn.close()
                return None
            rows = conn.execute(
                "SELECT sheet_name, row_count FROM schema_fingerprints WHERE file_path = ? ORDER BY id",
                (paths[0][0],),
            ).fetchall()
        conn.close()
    except Exception:
        return None

    if not rows:
        return None
    if len(rows) == 1:
        return f"Das Blatt '{rows[0][0]}' hat {int(rows[0][1] or 0)} Zeilen."
    total_rows = sum(int(row[1] or 0) for row in rows)
    sheet_parts = ", ".join(f"{sheet}: {int(count or 0)}" for sheet, count in rows)
    return f"Die Arbeitsmappe hat insgesamt {total_rows} Zeilen über {len(rows)} Blätter ({sheet_parts})."


def _get_first_sheet(file_reference: str) -> Optional[str]:
    """Get the first sheet name for a file from schema_store.db."""
    import sqlite3

    db_path = get_engine_db_path()
    if not db_path.exists():
        return None

    try:
        conn = sqlite3.connect(str(db_path))
        if _looks_like_path(file_reference):
            resolved_path = str(Path(file_reference).expanduser().resolve())
            cursor = conn.execute(
                "SELECT sheet_name FROM schema_fingerprints WHERE file_path = ? ORDER BY id LIMIT 1",
                (resolved_path,),
            )
        else:
            paths = conn.execute(
                "SELECT DISTINCT file_path FROM schema_fingerprints WHERE file_name = ? ORDER BY file_path",
                (file_reference,),
            ).fetchall()
            if len(paths) != 1:
                conn.close()
                return None
            cursor = conn.execute(
                "SELECT sheet_name FROM schema_fingerprints WHERE file_path = ? ORDER BY id LIMIT 1",
                (paths[0][0],),
            )
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """CLI entry point for end-to-end testing."""
    if len(sys.argv) < 3:
        print("Verwendung: python agent.py <Frage> <Dateiname>")
        print('Beispiel:   python agent.py "Was ist der Gewinn 2023?" datei.xlsx')
        print('Beispiel:   python agent.py "Was berechnet Zelle D14?" datei.xlsx')
        sys.exit(1)

    question = sys.argv[1]
    file_name = sys.argv[2]

    print(f"Frage: {question}")
    print(f"Datei: {file_name}")
    print("=" * 60)

    result = ask(question, file_name)

    print(f"\nAntwort:        {result['answer']}")
    print(f"Route:          {result['route_used']}")
    print(f"Fallback:       {'Ja' if result['fallback_used'] else 'Nein'}")
    print(f"Hybrid:         {'Ja' if result['hybrid_mode'] else 'Nein'}")
    print(f"RAG-Chunks:     {result['rag_chunks_used']}")

    if result['clarification_needed']:
        print(f"Rückfrage:      {result['clarification_question']}")
    if result['sql_result']:
        print(f"SQL-Ergebnis:   {result['sql_result'].get('result_count', 0)} Zeilen")
        print(f"SQL:            {result['sql_result'].get('sql_generated', 'N/A')}")
    if result['error']:
        print(f"Fehler:         {result['error']}")
        if (
            "Dateipfad nicht gefunden" in result["error"]
            or "Kein Schema gefunden fuer Datei" in result["error"]
        ):
            sys.exit(1)


if __name__ == "__main__":
    main()
