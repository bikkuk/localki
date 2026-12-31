"""
engine_config.py

Configuration access for the Spreadsheet Evidence Engine.

App 1's ``app_config.py`` (config.json next to the module) was absorbed in
Task 1.2: ``backend/app/core/config.py`` (pydantic-settings, ``RAG_`` env
prefix, ``backend/.env``) is the single source of truth. Every value resolves
in this order:

1. Explicit overrides injected via :func:`configure` (tests and callers that
   must pin paths — groundwork for trust repair #6).
2. Legacy ``LOCALKI_*`` environment variables (App 1 compatibility).
3. The application settings object (``app.core.config.settings``) when the
   ``app`` package is importable — the normal case for API, CLI and tests
   run from ``backend/``. The import is lazy and fault tolerant so the
   engine stays importable standalone; it never imports FastAPI.
4. App 1 semantic defaults (model names, BGE-M3 choice) — unchanged per
   PROJECT.md 4.1 "Must NOT change".

There is deliberately no cwd-relative database default anymore: all engine
storage resolves under the application data directory. That removes App 1's
"DB path duality" defect (PROJECT.md 2.3.5) at the engine seam — the CLI,
the API routes and the tests all resolve the same paths by construction.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# Offline-first posture (fully-local operation is a hard constraint).
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("OLLAMA_NUM_GPU", "99")

DEFAULT_OLLAMA_MODEL = "qwen2.5:14b"
DEFAULT_REASONING_MODEL = "qwen2.5:14b"
DEFAULT_NUM_CTX = 8192
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-m3"
DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-v2-m3"
DEFAULT_CHROMA_EMBEDDING_MODE = "bge"
DEFAULT_CHROMA_COLLECTION_BASE = "localki_tax_docs"
DEFAULT_BGE_DEVICE = "cuda"
DEFAULT_DATA_DIR = Path.home() / ".rag-workstation" / "data"

_overrides: dict[str, Any] = {}


class TorchRuntimeReadinessError(RuntimeError):
    """Raised when a local transformer path is not ready for CUDA execution."""

    def __init__(self, status: dict[str, Any]) -> None:
        self.status = status
        super().__init__(str(status.get("message", "PyTorch/CUDA runtime not ready.")))


def configure(**values: Any) -> None:
    """Inject explicit engine settings; passing ``None`` clears an override.

    Known keys: ``ollama_url``, ``ollama_model``, ``reasoning_model``,
    ``embedding_model``, ``reranker_model``, ``chroma_embedding_mode``,
    ``chroma_collection_base``, ``engine_db_path``, ``engine_chroma_dir``,
    ``engine_log_dir``, ``bge_device``, ``schema_row_cap``,
    ``formula_row_cap``.
    """
    for key, value in values.items():
        if value is None:
            _overrides.pop(key, None)
        else:
            _overrides[key] = value


def reset_configuration() -> None:
    """Clear all injected overrides (test teardown helper)."""
    _overrides.clear()


def _app_settings() -> Any:
    """Return the application settings object when available, else ``None``."""
    try:
        from app.core.config import settings  # pydantic-settings only, no FastAPI
    except Exception:
        return None
    return settings


def _resolve(key: str, settings_attr: str, env_vars: tuple[str, ...], default: Any) -> Any:
    """Resolve one value: override > legacy env > app settings > default."""
    if key in _overrides:
        return _overrides[key]
    for env_var in env_vars:
        raw = os.getenv(env_var)
        if raw is not None and str(raw).strip():
            return str(raw).strip()
    settings_obj = _app_settings()
    if settings_obj is not None:
        value = getattr(settings_obj, settings_attr, None)
        if value is not None and str(value).strip():
            return value
    return default


# ---------------------------------------------------------------------------
# Model and endpoint configuration
# ---------------------------------------------------------------------------


def get_ollama_url() -> str:
    """Return the configured Ollama base URL (shared with the document path).

    There is deliberately no hardcoded fallback endpoint (trust repair 2.5):
    the app settings default (``app/core/config.py``) is the single source of
    truth. If neither an override, a legacy env var nor the app settings are
    available, refuse loudly instead of silently calling a guessed port.
    """
    value = _resolve("ollama_url", "ollama_base_url", ("LOCALKI_OLLAMA_URL",), None)
    if value is None or not str(value).strip():
        raise RuntimeError(
            "Ollama base URL is not configured. Set RAG_OLLAMA_BASE_URL "
            "(app settings), LOCALKI_OLLAMA_URL, or inject it via "
            "engine_config.configure(ollama_url=...)."
        )
    return str(value).rstrip("/")


def get_ollama_model() -> str:
    """Return the configured engine chat model name."""
    return str(
        _resolve("ollama_model", "engine_chat_model", ("LOCALKI_OLLAMA_MODEL",), DEFAULT_OLLAMA_MODEL)
    ).strip()


def get_num_ctx() -> int:
    """Return the explicit context window for Ollama calls.

    Never fall back to "whatever the server decides": an unset num_ctx makes
    the effective window depend on server env and free VRAM, and Ollama
    truncates oversized prompts silently (app/core/ollama_guard.py).
    """
    value = _resolve("num_ctx", "ollama_num_ctx", ("LOCALKI_OLLAMA_NUM_CTX",), DEFAULT_NUM_CTX)
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        return DEFAULT_NUM_CTX
    return resolved if resolved > 0 else DEFAULT_NUM_CTX


def get_required_startup_model() -> str:
    """Return the required local Ollama model for startup trust checks."""
    return get_ollama_model()


def get_reasoning_model() -> str:
    """Return the configured reasoning model name."""
    return str(
        _resolve(
            "reasoning_model",
            "engine_reasoning_model",
            ("LOCALKI_REASONING_MODEL",),
            DEFAULT_REASONING_MODEL,
        )
    ).strip()


def get_embedding_model() -> str:
    """Return the configured local embedding model reference."""
    return str(
        _resolve(
            "embedding_model",
            "engine_embedding_model",
            ("LOCALKI_EMBEDDING_MODEL",),
            DEFAULT_EMBEDDING_MODEL,
        )
    ).strip()


def get_reranker_model() -> str:
    """Return the configured local reranker model reference."""
    return str(
        _resolve(
            "reranker_model",
            "engine_reranker_model",
            ("LOCALKI_RERANKER_MODEL",),
            DEFAULT_RERANKER_MODEL,
        )
    ).strip()


def get_chroma_embedding_mode() -> str:
    """Return the configured Chroma embedding mode (``bge`` or ``hash``)."""
    raw_mode = str(
        _resolve(
            "chroma_embedding_mode",
            "engine_chroma_embedding_mode",
            ("LOCALKI_CHROMA_EMBED_MODE",),
            DEFAULT_CHROMA_EMBEDDING_MODE,
        )
    ).strip().casefold()
    if raw_mode in {"bge", "bge-m3", "sentence-transformer", "sentence_transformer"}:
        return "bge"
    return "hash"


def get_chroma_collection_name(base_name: str | None = None) -> str:
    """Return the Chroma collection name for the active embedding mode."""
    if base_name is None:
        base_name = str(
            _resolve(
                "chroma_collection_base",
                "engine_chroma_collection_base",
                ("LOCALKI_CHROMA_COLLECTION_BASE",),
                DEFAULT_CHROMA_COLLECTION_BASE,
            )
        ).strip()
    if get_chroma_embedding_mode() == "bge":
        return f"{base_name}_bge_m3"
    return base_name


def get_schema_row_cap() -> int | None:
    """Return the optional per-sheet ingest row cap (trust repair 2.1).

    ``None`` (default) means ingest fully — there is no silent sampling cap
    anymore. When a positive cap is configured, sheets above it are not
    ingested at all: they are persisted as ``INCOMPLETE`` and every query
    touching them is refused (refuse-don't-truncate; no partial data).
    """
    value = _resolve("schema_row_cap", "engine_schema_row_cap", ("LOCALKI_SCHEMA_ROW_CAP",), None)
    if value is None or not str(value).strip():
        return None
    try:
        cap = int(str(value).strip())
    except ValueError:
        return None
    return cap if cap > 0 else None


DEFAULT_FORMULA_ROW_CAP = 10000


def get_formula_row_cap() -> int | None:
    """Return the per-sheet formula capture row cap (trust repair 2.4).

    Unlike the 2.1 value-ingest cap this never refuses anything: values always
    ingest fully. Sheets above this cap get their formulas captured only up to
    the cap and are persisted as ``PARTIAL`` in ``sheet_formula_status`` —
    loudly, per sheet, instead of the old silent workbook-wide skip. ``0`` or
    a negative value disables the cap (full formula capture for every sheet).
    Default: 10000 (App 1's ``FORMULA_LOAD_ROW_CAP``).
    """
    value = _resolve(
        "formula_row_cap",
        "engine_formula_row_cap",
        ("LOCALKI_FORMULA_ROW_CAP",),
        DEFAULT_FORMULA_ROW_CAP,
    )
    if value is None or not str(value).strip():
        return DEFAULT_FORMULA_ROW_CAP
    try:
        cap = int(str(value).strip())
    except ValueError:
        return DEFAULT_FORMULA_ROW_CAP
    return cap if cap > 0 else None


def get_bge_device() -> str:
    """Return the requested device for local BGE models (``cuda`` or ``cpu``)."""
    raw_device = str(
        _resolve("bge_device", "bge_device", ("LOCALKI_TORCH_DEVICE",), DEFAULT_BGE_DEVICE)
    ).strip().casefold()
    if raw_device in {"cuda", "gpu"}:
        return "cuda"
    return "cpu"


# ---------------------------------------------------------------------------
# Storage paths (always under the application data directory)
# ---------------------------------------------------------------------------


def _default_engine_root() -> Path:
    """Return the engine data root: ``<data_dir>/spreadsheet``."""
    settings_obj = _app_settings()
    if settings_obj is not None:
        data_dir = getattr(settings_obj, "data_dir", None)
        if data_dir:
            return Path(data_dir) / "spreadsheet"
    return DEFAULT_DATA_DIR / "spreadsheet"


def get_engine_db_path() -> Path:
    """Return the engine SQLite path (default: central ``localki.sqlite3``, 3.1)."""
    value = _resolve("engine_db_path", "engine_db_path", ("LOCALKI_ENGINE_DB_PATH",), None)
    if value is not None:
        path = Path(value)
    else:
        settings_obj = _app_settings()
        central = getattr(settings_obj, "central_db_path", None) if settings_obj else None
        path = Path(central) if central else DEFAULT_DATA_DIR / "localki.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def get_chroma_persist_dir() -> Path:
    """Return the engine ChromaDB persistence directory."""
    value = _resolve("engine_chroma_dir", "engine_chroma_dir", ("LOCALKI_ENGINE_CHROMA_DIR",), None)
    path = Path(value) if value is not None else _default_engine_root() / "chroma"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_engine_log_dir() -> Path:
    """Return the engine log directory (runtime JSONL + rotating warning log)."""
    value = _resolve("engine_log_dir", "engine_log_dir", ("LOCALKI_ENGINE_LOG_DIR",), None)
    path = Path(value) if value is not None else _default_engine_root() / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_config() -> dict[str, Any]:
    """Return the effective engine configuration snapshot (read-only).

    Successor of App 1's config.json loader; kept for consumers that inspect
    configuration as a dict (e.g. runtime observability).
    """
    return {
        "ollama_model": get_ollama_model(),
        "ollama_url": get_ollama_url(),
        "reasoning_model": get_reasoning_model(),
        "embedding_model": get_embedding_model(),
        "reranker_model": get_reranker_model(),
        "chroma_embedding_mode": get_chroma_embedding_mode(),
        "torch_device": get_bge_device(),
        "engine_db_path": str(get_engine_db_path()),
        "engine_chroma_dir": str(get_chroma_persist_dir()),
        "engine_log_dir": str(get_engine_log_dir()),
    }


# ---------------------------------------------------------------------------
# Torch runtime readiness (unchanged semantics from App 1)
# ---------------------------------------------------------------------------


def _get_configured_torch_device() -> str:
    """Return the explicit torch device request (``cuda``, ``cpu`` or '')."""
    raw_device = get_bge_device()
    if raw_device in {"cuda", "gpu"}:
        return "cuda"
    if raw_device == "cpu":
        return "cpu"
    return ""


def get_preferred_torch_device() -> str:
    """Return the preferred runtime device for local transformer models."""
    configured_device = _get_configured_torch_device()
    if configured_device:
        return configured_device

    try:
        import torch  # type: ignore

        if torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    return "cpu"


def get_torch_runtime_summary() -> dict[str, Any]:
    """Return a compact runtime summary for the local PyTorch accelerator state."""
    summary: dict[str, Any] = {
        "preferred_device": get_preferred_torch_device(),
        "requested_device": _get_configured_torch_device() or "auto",
        "torch_version": "",
        "cuda_version": "",
        "cuda_available": False,
        "device_count": 0,
        "device_name": "",
    }
    try:
        import torch  # type: ignore

        summary["torch_version"] = getattr(torch, "__version__", "")
        summary["cuda_version"] = str(getattr(getattr(torch, "version", None), "cuda", "") or "")
        summary["cuda_available"] = bool(torch.cuda.is_available())
        summary["device_count"] = int(torch.cuda.device_count())
        if summary["cuda_available"] and summary["preferred_device"] != "cpu":
            summary["preferred_device"] = "cuda"
            try:
                summary["device_name"] = torch.cuda.get_device_name(0)
            except Exception:
                summary["device_name"] = ""
    except Exception:
        pass
    return summary


def get_local_transformer_runtime_status(purpose: str) -> dict[str, Any]:
    """Return a structured readiness verdict for local embedding/reranker execution."""
    summary: dict[str, Any] = {
        "status": "not_ready",
        "purpose": str(purpose or "").strip() or "local_transformer",
        "device": "cpu",
        "torch_version": "",
        "cuda_version": "",
        "cuda_available": False,
        "device_count": 0,
        "device_name": "",
        "diagnostic": "",
        "message": "",
    }
    try:
        import torch  # type: ignore
    except Exception as exc:
        summary["diagnostic"] = f"torch import failed: {exc}"
        summary["message"] = (
            f"PyTorch runtime not ready for {summary['purpose']}: {summary['diagnostic']}"
        )
        return summary

    summary["torch_version"] = str(getattr(torch, "__version__", "") or "")
    summary["cuda_version"] = str(getattr(getattr(torch, "version", None), "cuda", "") or "")
    try:
        summary["cuda_available"] = bool(torch.cuda.is_available())
        summary["device_count"] = int(torch.cuda.device_count())
    except Exception as exc:
        summary["diagnostic"] = f"torch cuda probe failed: {exc}"
        summary["message"] = (
            f"PyTorch runtime not ready for {summary['purpose']}: {summary['diagnostic']}"
        )
        return summary

    if summary["cuda_available"]:
        summary["status"] = "ready"
        summary["device"] = "cuda"
        try:
            summary["device_name"] = str(torch.cuda.get_device_name(0) or "")
        except Exception:
            summary["device_name"] = ""
        summary["diagnostic"] = (
            f"cuda available | torch {summary['torch_version']} | "
            f"cuda {summary['cuda_version'] or 'unknown'} | "
            f"device {summary['device_name'] or 'unknown'}"
        )
        summary["message"] = f"CUDA runtime ready for {summary['purpose']}."
        return summary

    summary["status"] = "degraded"
    summary["diagnostic"] = (
        f"cuda unavailable | torch {summary['torch_version'] or 'unknown'} | "
        f"cuda {summary['cuda_version'] or 'none'} | device_count {summary['device_count']}"
    )
    summary["message"] = (
        f"PyTorch CUDA runtime degraded for {summary['purpose']}: {summary['diagnostic']}"
    )
    return summary


def require_local_transformer_runtime(purpose: str) -> dict[str, Any]:
    """Return runtime status only when CUDA execution is ready."""
    status = get_local_transformer_runtime_status(purpose)
    preferred_device = get_preferred_torch_device()
    requested_device = _get_configured_torch_device()
    status["requested_device"] = requested_device or "auto"
    status["preferred_device"] = preferred_device

    if status.get("status") == "ready":
        return status

    raise TorchRuntimeReadinessError(status)
