"""Where the two ONNX files live, and what happens when they do not.

RAGFlow reaches for a model hub at first use. The user's workstation is offline,
so that is a hang followed by a stack trace in English. Here a missing model
is an ordinary German refusal naming the fix (spec §3 D3).
"""

from __future__ import annotations

import threading
from pathlib import Path

from app.core.config import settings
from app.ocr._deepdoc import LayoutModel, TableModel

# The ONLY model files this app knows. The detector/recognizer pair is
# deliberately absent — see _deepdoc.py's header.
_MODEL_FILES = {"layout": "layout.onnx", "tsr": "tsr.onnx"}

_lock = threading.Lock()
_cache: dict[str, object] = {}


class OcrModelsMissingError(RuntimeError):
    """The geometry models are not on this machine."""


def model_dir() -> Path:
    return Path(settings.ocr_model_dir)


def model_path(name: str, model_dir: Path | None = None) -> Path:
    file_name = _MODEL_FILES.get(name)
    if file_name is None:
        raise ValueError(f"Unbekanntes OCR-Modell: {name!r}")
    directory = Path(model_dir) if model_dir is not None else globals()["model_dir"]()
    path = directory / file_name
    if not path.is_file():
        raise OcrModelsMissingError(
            "Die Texterkennung ist auf diesem Rechner nicht einsatzbereit: "
            f"die Modelldatei {file_name} fehlt in {directory}. "
            "Einmalig auf einem Rechner mit Internetzugang ausfuehren: "
            "python backend/scripts/fetch_ocr_models.py"
        )
    return path


def layout_model() -> LayoutModel:
    return _cached("layout", LayoutModel)


def table_model() -> TableModel:
    return _cached("tsr", TableModel)


def _cached(name: str, factory):
    with _lock:
        model = _cache.get(name)
        if model is None:
            model = factory(model_path(name))
            _cache[name] = model
        return model


def reset_cache() -> None:
    """Tests only: drop the loaded sessions."""
    with _lock:
        _cache.clear()
