"""Re-embed the document index onto a new embedder, without re-parsing sources.

Why not a plain re-ingest: on this machine 35 of 91 recorded source files no
longer exist on disk (checked 2026-07-30) — including 4 in one project and 2 in another. Deleting and re-ingesting from source would permanently destroy those
documents. The stored chunk TEXT is intact (5,923/5,923 non-empty, 6.45 MB), so
re-embedding that text carries everything forward and depends on no source file.

What this fixes: the stale-vector problem (PROJECT.md 3.5) — vectors built
before Ollama >=0.30 changed nomic-embed-text's input handling, against queries
embedded now. What it deliberately does NOT do: re-chunk. The lower
`max_chunk_chars` (4500) and the parser fixes apply to newly ingested documents
only. That is the price of not losing the 35 orphaned sources, and it is worth
paying.

Always writes to a NEW app-home. The live store is opened read-only and is never
modified — verify the copy, then swap by hand.

    backend\\.venv\\Scripts\\python.exe backend\\scripts\\reembed_store.py --target E:\\LocalKI-reindex
    ... --model bge-m3 --dry-run
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from pathlib import Path

import chromadb
import httpx
from chromadb.config import Settings as ChromaSettings

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.core.config import settings  # noqa: E402

CANARY = "Umsatzsteuer VORANMELDUNG Berlin GmbH — Abschreibung nach § 7 Abs. 4 EStG"
COLLECTIONS = ("knowledge_chunks", "help_kb")
BATCH = 32


def embed(model: str, texts: list[str], base_url: str) -> list[list[float]]:
    """Embed with retry.

    A run on 2026-07-30 died at chunk 2304/5923 on a bare 400 from /api/embed.
    Re-checking afterwards, every batch in that window — and the largest chunks
    in the collection (5,999 chars) — embedded fine: the failure was transient,
    caused by qwen2.5:14b still holding VRAM from an earlier benchmark while
    bge-m3 loaded (the contention noted in PROJECT.md 6.3). A rebuild of the
    whole corpus must not lose 40 minutes to one blip, and the original code
    also discarded the response body, which made the cause invisible.
    """
    out: list[list[float]] = []
    with httpx.Client(timeout=600.0) as client:
        for i in range(0, len(texts), BATCH):
            batch = [t if t and t.strip() else " " for t in texts[i:i + BATCH]]
            last = ""
            for attempt in range(5):
                try:
                    resp = client.post(f"{base_url}/api/embed",
                                       json={"model": model, "input": batch})
                    if resp.status_code == 200:
                        out.extend(resp.json()["embeddings"])
                        break
                    last = f"HTTP {resp.status_code}: {resp.text[:300]}"
                except httpx.RequestError as exc:
                    last = f"{type(exc).__name__}: {exc}"
                wait = 2 * (attempt + 1)
                print(f"    [retry {attempt + 1}/5 in {wait}s] {last}", flush=True)
                time.sleep(wait)
            else:
                raise RuntimeError(
                    f"embedding failed after 5 attempts at item {i} "
                    f"(batch of {len(batch)}, longest {max(len(t) for t in batch)} chars): {last}"
                )
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True, help="new app-home (must not exist)")
    ap.add_argument("--model", default="bge-m3")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    base_url = settings.ollama_base_url.rstrip("/")
    source_home = Path(settings.app_home)
    target_home = Path(args.target)
    source_chroma = Path(settings.chroma_dir)

    print(f"source app-home : {source_home}")
    print(f"target app-home : {target_home}")
    print(f"embedder        : {args.model}\n")

    if target_home.exists():
        sys.exit(f"[ABORT] target already exists: {target_home}")

    # canary first — proves the model answers before anything is copied
    canary_vec = embed(args.model, [CANARY], base_url)[0]
    print(f"canary: dim={len(canary_vec)}\n")

    src_client = chromadb.PersistentClient(
        path=str(source_chroma), settings=ChromaSettings(anonymized_telemetry=False))
    plan = {}
    for name in COLLECTIONS:
        try:
            plan[name] = src_client.get_collection(name).count()
        except Exception:
            print(f"  (no collection {name!r} — skipping)")
    for name, count in plan.items():
        print(f"  {name:20s} {count:6d} chunks")
    total = sum(plan.values())
    print(f"  {'TOTAL':20s} {total:6d}\n")

    if args.dry_run:
        print("dry run — nothing written.")
        return

    print("copying app-home (live store is not modified) …", flush=True)
    shutil.copytree(source_home, target_home)
    target_chroma = target_home / source_chroma.relative_to(source_home)
    shutil.rmtree(target_chroma)
    target_chroma.mkdir(parents=True, exist_ok=True)

    dst_client = chromadb.PersistentClient(
        path=str(target_chroma), settings=ChromaSettings(anonymized_telemetry=False))

    started = time.time()
    for name, count in plan.items():
        src = src_client.get_collection(name)
        dst = dst_client.get_or_create_collection(name, metadata={"hnsw:space": "cosine"})
        done = 0
        while done < count:
            got = src.get(limit=256, offset=done, include=["documents", "metadatas"])
            ids, docs, metas = got["ids"], got["documents"], got["metadatas"]
            if not ids:
                break
            dst.upsert(ids=ids, documents=docs, metadatas=metas,
                       embeddings=embed(args.model, docs, base_url))
            done += len(ids)
            print(f"  {name}: {done}/{count}", flush=True)

    # The guard neither RAGFlow nor LocalAI has: same model name + same dimension
    # + drifted runtime is undetectable without a stored reference vector.
    (target_home / "embedder_canary.json").write_text(json.dumps({
        "model": args.model,
        "dim": len(canary_vec),
        "probe": CANARY,
        "vector": canary_vec,
        "note": "Re-embed this probe at boot and compare. A mismatch under an "
                "unchanged model name means the runtime changed — the failure "
                "that made this rebuild necessary (PROJECT.md 3.5).",
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\ndone in {time.time() - started:.0f}s")
    print(f"canary written: {target_home / 'embedder_canary.json'}")
    print(f"\nVerify before swapping:\n"
          f"  set RAG_APP_HOME={target_home}\n"
          f"  set RAG_OLLAMA_EMBEDDING_MODEL={args.model}\n"
          f"  backend\\.venv\\Scripts\\python.exe backend\\benchmarks\\run_benchmark.py")


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    main()
