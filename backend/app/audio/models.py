"""Where the speech model lives, and what happens when it does not.

Same contract as ``app.ocr.models`` (5.3 D3, restated as 5.4 D2): the app
never downloads anything. On the user's offline workstation a reach for the
HuggingFace hub is a hang followed by an English stack trace; here a missing
model is an ordinary German refusal naming the one command that fixes it.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from app.audio.cuda import choose_device
from app.core.config import settings

logger = logging.getLogger(__name__)

# CTranslate2 needs all of these in the model directory before it will load.
_REQUIRED_FILES = ("model.bin", "config.json", "tokenizer.json", "vocabulary.json")

_lock = threading.Lock()
_cache: dict[tuple[str, str, str], object] = {}


class AsrModelMissingError(RuntimeError):
    """The speech model is not on this machine."""


def model_dir() -> Path:
    return Path(settings.asr_model_dir)


def model_path(name: str = "", base_dir: Path | None = None) -> Path:
    """The directory holding one model, or a German refusal naming the fix."""
    model_name = name or settings.asr_model_name
    directory = Path(base_dir) if base_dir is not None else model_dir()
    path = directory / model_name
    missing = [f for f in _REQUIRED_FILES if not (path / f).is_file()]
    if missing:
        raise AsrModelMissingError(
            "Die Spracherkennung ist auf diesem Rechner nicht einsatzbereit: "
            f"das Modell {model_name} fehlt in {directory} "
            f"({', '.join(missing)}). "
            "Einmalig auf einem Rechner mit Internetzugang ausfuehren: "
            "python backend/scripts/fetch_asr_model.py"
        )
    return path


def load_model(name: str = ""):
    """A cached ``faster_whisper.WhisperModel``, one per (model, device) pair."""
    model_name = name or settings.asr_model_name
    device, compute_type = choose_device(settings.asr_device)
    if settings.asr_compute_type:
        compute_type = settings.asr_compute_type
    key = (model_name, device, compute_type)
    with _lock:
        model = _cache.get(key)
        if model is not None:
            return model
        path = model_path(model_name)
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:  # pragma: no cover - dependency is pinned
            raise AsrModelMissingError(
                "Die Spracherkennung ist nicht installiert: faster-whisper fehlt "
                "in dieser Umgebung."
            ) from exc
        logger.info("Lade Sprachmodell %s auf %s (%s)", model_name, device, compute_type)
        model = WhisperModel(str(path), device=device, compute_type=compute_type)
        _cache[key] = model
        return model


def describe() -> dict:
    """What a refusal or an announcement may say about the runtime."""
    device, compute_type = choose_device(settings.asr_device)
    return {
        "model_name": settings.asr_model_name,
        "device": device,
        "compute_type": settings.asr_compute_type or compute_type,
        "model_dir": str(model_dir()),
    }


def reset_cache() -> None:
    """Tests only: drop the loaded models."""
    with _lock:
        _cache.clear()
