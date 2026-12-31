"""Fetch the two DeepDoc geometry models. Run ONCE, on a connected machine.

The app itself never downloads anything (spec §3 D3). Copy the resulting
directory to an offline workstation, or point RAG_OCR_MODEL_DIR at it.

    python backend/scripts/fetch_ocr_models.py

Deliberately fetches ONLY the layout and table-structure models. The
detector/recognizer pair belongs to a model that cannot spell German (spec §2).
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

REPO = "InfiniFlow/deepdoc"
WANTED = ("layout.onnx", "tsr.onnx")


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.core.config import settings
    from huggingface_hub import hf_hub_download

    destination = Path(settings.ocr_model_dir)
    destination.mkdir(parents=True, exist_ok=True)
    for name in WANTED:
        target = destination / name
        if target.is_file():
            print(f"{name}: bereits vorhanden ({target.stat().st_size / 1e6:.1f} MB)")
            continue
        print(f"{name}: laedt ...")
        shutil.copyfile(hf_hub_download(REPO, name), target)
        print(f"{name}: {target.stat().st_size / 1e6:.1f} MB -> {target}")
    print(f"\nFertig. Modellverzeichnis: {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
