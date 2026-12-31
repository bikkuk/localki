"""Fetch the faster-whisper speech model. Run ONCE, on a connected machine.

The app itself never downloads anything (spec 5.4 D2). Copy the resulting
directory to an offline workstation, or point RAG_ASR_MODEL_DIR at it.

    python backend/scripts/fetch_asr_model.py            (large-v3, ~3.1 GB)
    python backend/scripts/fetch_asr_model.py medium     (a smaller tier)

large-v3 is the default for a reason that was measured, not assumed: the
small tiers turn German tax vocabulary into nonsense. On the spec's fixture
`tiny` produced "der Aufrissverlingung" for *Dauerfristverlaengerung* and
"Rausch mit" for *Frau Schmidt*; large-v3 got every word right.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPOS = {
    "large-v3": "Systran/faster-whisper-large-v3",
    "medium": "Systran/faster-whisper-medium",
    "small": "Systran/faster-whisper-small",
    "tiny": "Systran/faster-whisper-tiny",
}

# The weights plus what CTranslate2 needs to tokenise. No *.pt, no README.
WANTED = ["*.bin", "config.json", "tokenizer.json", "vocabulary.json", "preprocessor_config.json"]


def main(argv: list[str]) -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.core.config import settings
    from huggingface_hub import snapshot_download

    name = argv[1] if len(argv) > 1 else settings.asr_model_name
    repo = REPOS.get(name)
    if repo is None:
        print(f"Unbekanntes Modell: {name!r}. Bekannt: {', '.join(REPOS)}")
        return 2

    destination = Path(settings.asr_model_dir) / name
    destination.mkdir(parents=True, exist_ok=True)
    print(f"{name}: laedt nach {destination} ...")
    snapshot_download(repo, local_dir=str(destination), allow_patterns=WANTED)

    total = sum(f.stat().st_size for f in destination.rglob("*") if f.is_file())
    print(f"{name}: {total / 1e9:.2f} GB -> {destination}")
    print("\nFertig. Modellverzeichnis: " + str(Path(settings.asr_model_dir)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
