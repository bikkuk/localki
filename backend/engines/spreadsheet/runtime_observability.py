"""
runtime_observability.py

Local-only runtime transparency helpers for LocalKI.
Records which stages ran on CPU/GPU/local Ollama and exposes a compact
hardware/runtime snapshot for the GUI and future tuning.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from logging.handlers import RotatingFileHandler
from datetime import datetime
from pathlib import Path
from typing import Any

import requests

from .engine_config import (
    get_engine_db_path,
    get_engine_log_dir,
    get_chroma_embedding_mode,
    get_embedding_model,
    get_ollama_model,
    get_ollama_url,
    get_required_startup_model,
    get_reasoning_model,
    get_reranker_model,
    get_torch_runtime_summary,
    load_config,
)


def _runtime_log_path() -> Path:
    """Runtime JSONL event log location (engine log dir)."""
    return get_engine_log_dir() / "runtime_execution_log.jsonl"


def _persistent_log_path() -> Path:
    """Rotating WARNING+ log location (engine log dir)."""
    return get_engine_log_dir() / "localki.log"

OLLAMA_UNREACHABLE_MESSAGE = (
    "Ollama ist nicht erreichbar. Bitte starten Sie Ollama und laden Sie das Modell qwen2.5:14b. "
    "Befehl: ollama pull qwen2.5:14b"
)
OLLAMA_MODEL_MISSING_MESSAGE = (
    "Modell qwen2.5:14b nicht gefunden. Bitte führen Sie aus: ollama pull qwen2.5:14b"
)


class _ConfigAwareRotatingHandler(RotatingFileHandler):
    """Rotating handler that follows the CONFIGURED engine log dir per record.

    The plain RotatingFileHandler bakes its target path in at construction —
    with the handler installed at import time, every warning in the process
    kept landing in the store configured at import (the production store for
    test runs; trust repair 2.6). Re-resolving on emit keeps the handler in
    step with engine_config overrides and never touches a store until a
    WARNING is actually logged (delay=True).
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            target = os.path.abspath(str(_persistent_log_path()))
            if target != self.baseFilename:
                self.close()
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                self.baseFilename = target
        except Exception:  # resolution must never break logging itself
            pass
        try:
            super().emit(record)
        finally:
            # Never hold the file open between records: WARNINGs are rare and
            # an open handle would block temp-dir cleanup on Windows when a
            # test redirects the log dir.
            self.close()


def _configure_persistent_warning_log() -> None:
    """Attach a rotating WARNING+ file handler without removing console logging."""
    root_logger = logging.getLogger()
    if any(
        isinstance(handler, _ConfigAwareRotatingHandler)
        for handler in root_logger.handlers
    ):
        return

    if not root_logger.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s [%(levelname)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        root_logger.addHandler(stream_handler)

    if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
        root_logger.setLevel(logging.INFO)

    file_handler = _ConfigAwareRotatingHandler(
        _persistent_log_path(),
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
        delay=True,  # no store is touched until a WARNING actually fires
    )
    file_handler.setLevel(logging.WARNING)
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    root_logger.addHandler(file_handler)


_configure_persistent_warning_log()

logger = logging.getLogger("runtime_observability")
_logged_once_keys: set[str] = set()


def _safe_write_jsonl(entry: dict[str, Any]) -> None:
    """Append one JSONL entry to the local runtime log."""
    with _runtime_log_path().open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _format_bytes(num_bytes: Any) -> str:
    """Format byte counts compactly for logs and GUI."""
    try:
        value = float(num_bytes)
    except (TypeError, ValueError):
        return ""

    units = ["B", "KB", "MB", "GB", "TB"]
    unit_index = 0
    while value >= 1024.0 and unit_index < len(units) - 1:
        value /= 1024.0
        unit_index += 1
    if unit_index == 0:
        return f"{int(value)} {units[unit_index]}"
    return f"{value:.1f} {units[unit_index]}"


def _infer_ollama_processor_mix(model_info: dict[str, Any]) -> str:
    """Infer whether an Ollama model appears CPU-only, GPU-backed, or mixed."""
    try:
        total_size = float(model_info.get("size") or 0)
        vram_size = float(model_info.get("size_vram") or 0)
    except (TypeError, ValueError):
        return "unknown"

    if vram_size <= 0:
        return "cpu_only_or_unknown"
    if total_size > 0 and vram_size >= (total_size * 0.98):
        return "gpu_full_or_nearly_full"
    if total_size > 0:
        return "cpu_gpu_mixed"
    return "gpu_backed"


def get_ollama_activity_summary(timeout: float = 1.5) -> dict[str, Any]:
    """Return a compact summary of currently loaded Ollama models."""
    summary: dict[str, Any] = {
        "reachable": False,
        "active_model_count": 0,
        "active_models": [],
        "error": "",
    }
    try:
        response = requests.get(f"{get_ollama_url()}/api/ps", timeout=timeout)
        response.raise_for_status()
        payload = response.json() or {}
        models = payload.get("models", []) or []
        summary["reachable"] = True
        summary["active_model_count"] = len(models)
        summary["active_models"] = [
            {
                "name": str(model.get("name", "")).strip(),
                "size": _format_bytes(model.get("size")),
                "size_vram": _format_bytes(model.get("size_vram")),
                "processor_mix": _infer_ollama_processor_mix(model),
            }
            for model in models
        ]
        return summary
    except Exception as exc:
        summary["error"] = str(exc)
        return summary


def get_ollama_startup_status(timeout: float = 5.0) -> dict[str, Any]:
    """Return startup trust-check status for the local Ollama runtime."""
    required_model = get_required_startup_model()
    status: dict[str, Any] = {
        "reachable": False,
        "required_model": required_model,
        "required_model_available": False,
        "installed_models": [],
        "tags_data": {},
        "error": "",
        "message": "",
    }
    try:
        response = requests.get(f"{get_ollama_url()}/api/tags", timeout=timeout)
        response.raise_for_status()
        tags_data = response.json() or {}
        installed_models = [
            str(model.get("name", "")).strip()
            for model in (tags_data.get("models", []) or [])
            if str(model.get("name", "")).strip()
        ]
        status["reachable"] = True
        status["tags_data"] = tags_data
        status["installed_models"] = installed_models
        status["required_model_available"] = required_model in installed_models
        if not status["required_model_available"]:
            status["message"] = OLLAMA_MODEL_MISSING_MESSAGE
            logger.warning(OLLAMA_MODEL_MISSING_MESSAGE)
        return status
    except Exception as exc:
        status["error"] = str(exc)
        status["message"] = OLLAMA_UNREACHABLE_MESSAGE
        logger.warning(OLLAMA_UNREACHABLE_MESSAGE)
        return status


def check_ollama_ready(
    timeout: float = 5.0,
    status: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return whether startup can proceed and the exact blocking message if not."""
    current_status = status if status is not None else get_ollama_startup_status(timeout=timeout)
    if not current_status.get("reachable"):
        return False, OLLAMA_UNREACHABLE_MESSAGE
    if not current_status.get("required_model_available"):
        return False, OLLAMA_MODEL_MISSING_MESSAGE
    return True, ""


def get_workbook_health_summary(file_path: str) -> dict[str, Any]:
    """Return compact workbook health counts from the local schema store."""
    summary: dict[str, Any] = {
        "canonical_fact_count": 0,
        "flagged_fact_count": 0,
        "error": "",
    }
    if not file_path or not get_engine_db_path().exists():
        return summary

    try:
        conn = sqlite3.connect(str(get_engine_db_path()))
        rows = conn.execute(
            """
            SELECT
                COUNT(*) AS canonical_fact_count,
                SUM(CASE WHEN COALESCE(flagged, 0) <> 0 THEN 1 ELSE 0 END) AS flagged_fact_count
            FROM workbook_canonical_facts
            WHERE file_path = ?
            """,
            (str(file_path),),
        ).fetchone()
        conn.close()
        if rows:
            summary["canonical_fact_count"] = int(rows[0] or 0)
            summary["flagged_fact_count"] = int(rows[1] or 0)
        return summary
    except Exception as exc:
        summary["error"] = str(exc)
        return summary


def _resolve_cuda_requirement() -> tuple[bool, str]:
    """Infer whether this LocalKI runtime should require Python CUDA support."""
    config = load_config()
    explicit_cuda_flag = str(
        os.getenv("LOCALKI_REQUIRE_CUDA")
        or config.get("require_cuda")
        or ""
    ).strip().casefold()
    explicit_device = str(
        os.getenv("LOCALKI_TORCH_DEVICE")
        or config.get("torch_device")
        or config.get("preferred_device")
        or ""
    ).strip().casefold()

    if explicit_cuda_flag in {"1", "true", "yes", "on"}:
        return True, explicit_cuda_flag
    if explicit_cuda_flag in {"0", "false", "no", "off"}:
        return False, explicit_cuda_flag

    if explicit_device in {"cuda", "gpu"}:
        return True, explicit_device
    if explicit_device in {"cpu"}:
        return False, explicit_device

    return False, "cpu"


def get_python_cuda_readiness(torch_summary: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return a startup/readiness verdict for the Python CUDA runtime."""
    torch_summary = torch_summary or get_torch_runtime_summary()
    requires_cuda, requirement_source = _resolve_cuda_requirement()
    cuda_available = bool(torch_summary.get("cuda_available"))
    torch_version = str(torch_summary.get("torch_version", "") or "unbekannt")
    cuda_version = str(torch_summary.get("cuda_version", "") or "keine")
    device_count = int(torch_summary.get("device_count", 0) or 0)
    device_name = str(torch_summary.get("device_name", "") or "").strip() or "keine"
    diagnostic = (
        f"torch cuda available: {'yes' if cuda_available else 'no'} | "
        f"torch version: {torch_version} | "
        f"cuda version string: {cuda_version} | "
        f"detected gpu: {device_name}"
    )
    return {
        "requires_cuda": requires_cuda,
        "requirement_source": requirement_source,
        "cuda_available": cuda_available,
        "torch_version": torch_version,
        "cuda_version": cuda_version,
        "device_count": device_count,
        "device_name": device_name,
        "blocked": bool(requires_cuda and not cuda_available),
        "diagnostic": diagnostic,
    }


def get_runtime_snapshot() -> dict[str, Any]:
    """Return a current runtime snapshot for transparency/UI display."""
    torch_summary = get_torch_runtime_summary()
    cuda_readiness = get_python_cuda_readiness(torch_summary)
    ollama_summary = get_ollama_activity_summary()
    preferred_device = torch_summary.get("preferred_device", "cpu") or "cpu"
    return {
        "captured_at": datetime.utcnow().isoformat(timespec="seconds"),
        "preferred_device": preferred_device,
        "torch": torch_summary,
        "python_cuda_readiness": cuda_readiness,
        "embedding_model": get_embedding_model(),
        "reranker_model": get_reranker_model(),
        "chroma_embedding_mode": get_chroma_embedding_mode(),
        "ollama_model": get_ollama_model(),
        "reasoning_model": get_reasoning_model(),
        "ollama_activity": ollama_summary,
        "runtime_log_path": str(_runtime_log_path()),
    }


def describe_runtime_snapshot(snapshot: dict[str, Any]) -> str:
    """Render a human-readable runtime snapshot for the GUI."""
    torch_summary = snapshot.get("torch", {}) or {}
    cuda_readiness = snapshot.get("python_cuda_readiness", {}) or {}
    preferred_device = snapshot.get("preferred_device", "cpu") or "cpu"
    torch_line = (
        f"PyTorch: {preferred_device.upper()} | Version: {torch_summary.get('torch_version', '—')}"
    )
    device_name = str(torch_summary.get("device_name", "") or "").strip()
    if device_name:
        torch_line += f" | Gerät: {device_name}"

    lines = [
        torch_line,
        (
            f"CUDA-Laufzeit: {'Ja' if cuda_readiness.get('cuda_available') else 'Nein'}"
            f" | CUDA-Version: {cuda_readiness.get('cuda_version', 'keine')}"
            f" | GPUs: {cuda_readiness.get('device_count', 0)}"
        ),
        f"Chroma-Embeddings: {snapshot.get('chroma_embedding_mode', 'hash')} | Modell: {snapshot.get('embedding_model', '—')}",
        f"Reranker: {snapshot.get('reranker_model', '—')}",
        f"Ollama Standard: {snapshot.get('ollama_model', '—')}",
        f"Ollama Reasoning: {snapshot.get('reasoning_model', '—')}",
    ]

    if cuda_readiness.get("blocked"):
        lines.insert(2, "Startpruefung: Blockiert - Python ohne CUDA-Unterstuetzung")

    ollama_activity = snapshot.get("ollama_activity", {}) or {}
    active_models = ollama_activity.get("active_models", []) or []
    if active_models:
        model_lines = []
        for model in active_models[:3]:
            mix = model.get("processor_mix", "unknown")
            size_vram = model.get("size_vram", "")
            size = model.get("size", "")
            usage = f"{mix}"
            if size_vram or size:
                usage += f" ({size_vram or '?'} VRAM / {size or '?'})"
            model_lines.append(f"{model.get('name', '—')}: {usage}")
        lines.append("Ollama aktiv: " + " | ".join(model_lines))
    elif ollama_activity.get("reachable"):
        lines.append("Ollama aktiv: kein Modell geladen")
    else:
        error = ollama_activity.get("error", "")
        lines.append(f"Ollama aktiv: nicht erreichbar{f' ({error})' if error else ''}")

    lines.append(f"Logdatei: {snapshot.get('runtime_log_path', str(_runtime_log_path()))}")
    return "\n".join(lines)


def log_runtime_event(
    component: str,
    stage: str,
    execution_mode: str,
    details: dict[str, Any] | None = None,
    *,
    once_key: str | None = None,
) -> dict[str, Any]:
    """Write one structured local runtime event and mirror it to normal logs."""
    if once_key and once_key in _logged_once_keys:
        return {}

    entry = {
        "timestamp": datetime.utcnow().isoformat(timespec="seconds"),
        "component": component,
        "stage": stage,
        "execution_mode": execution_mode,
        "details": details or {},
    }
    try:
        _safe_write_jsonl(entry)
    except Exception as exc:
        logger.warning("Runtime-Log konnte nicht geschrieben werden: %s", exc)
    logger.info(
        "Runtime stage [%s/%s] -> %s | %s",
        component,
        stage,
        execution_mode,
        json.dumps(details or {}, ensure_ascii=False, default=str),
    )
    if once_key:
        _logged_once_keys.add(once_key)
    return entry
