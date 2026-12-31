from __future__ import annotations
from pathlib import Path
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RAG_", env_file=".env", extra="ignore")

    app_name: str = "LocalKI Workstation"
    host: str = "127.0.0.1"
    port: int = 8000

    # Single storage root (trust repair 2.6). Every persistent artifact —
    # data_dir, chroma_dir, learning.db, sessions.db, structure_registry.db,
    # corrections, audit log, watcher state — resolves under this directory
    # unless a more specific setting overrides it. Point RAG_APP_HOME at a
    # throwaway directory and the whole backend runs against a throwaway store.
    app_home: Path = Path.home() / ".rag-workstation"
    data_dir: Path | None = None    # resolved: app_home/data
    chroma_dir: Path | None = None  # resolved: app_home/chroma

    # Central database (trust architecture 3.1): one localki.sqlite3 (WAL)
    # for sources, versions, jobs, audit — created/versioned exclusively by
    # app.core.central_db.run_migrations at backend startup. The engine
    # store folds into the same file (see engine_db_path below).
    central_db_path: Path | None = None  # resolved: data_dir/localki.sqlite3
    app_build: str = "unified-dev"       # recorded per applied migration (V3 10.4)

    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_chat_model: str = "qwen2.5:14b"
    ollama_embedding_model: str = "nomic-embed-text"

    # Explicit context window for every Ollama call (app/core/ollama_guard.py).
    # Ollama truncates oversized prompts silently, and without num_ctx the
    # effective window is whatever the server picks from its own env and free
    # VRAM (16384 and 2048 both observed on one machine in one session). A
    # figure shown to a Steuerberater must not depend on that. 8192 covers the
    # largest prompt this app assembles (analyst synthesis is capped at
    # RAG_CONTEXT_MAX_CHARS=6000 chars) with headroom; qwen2.5:14b trains to
    # 32768, so this can be raised if a prompt budget ever grows.
    ollama_num_ctx: int = 8192
    # The top-level ``think`` field of every chat/generate call. None = not
    # sent (the long-standing behaviour, right for qwen2.5:14b). Set it to
    # false before switching to a thinking model (gemma4, qwen3.x): against
    # this app's num_predict (256-2048) their hidden reasoning eats the whole
    # budget and the answer comes back EMPTY (HARDWARE_TIERS.md section 5).
    ollama_think: bool | None = None

    chunk_size: int = 1200
    chunk_overlap: int = 150
    min_chunk_size: int = 100
    # Hard ceiling for a single (table) chunk. Was 6000, which sat ON the
    # embedder's limit: nomic-embed-text reads ~2048 tokens, measured at ~5950
    # chars of German prose and less for figure-dense table rows. The largest
    # chunk in the live index was 5999 chars, i.e. it was being embedded with
    # its tail silently dropped. 4500 keeps table chunks inside the window even
    # at the poor chars/token ratio that amount- and paragraph-heavy rows hit.
    # Changing this changes chunk boundaries — it takes effect on re-index.
    max_chunk_chars: int = 4500
    # How many VECTOR candidates enter fusion. Deliberately decoupled from how
    # many hits are returned: BM25 and a reranker can only promote what is in
    # the pool, and the pool used to be top_k*2 = 10-16 chunks out of
    # thousands. (Replaces retrieval_top_k = 20, which nothing ever read.)
    retrieval_candidate_pool: int = 80
    # The harness's ceiling on hits handed to the model per documents.search.
    # Was the literal _MAX_SEARCH_TOP_K = 8. Kept at 8: every hit costs up to
    # ~1.5k chars of prompt, and 12 hits do not fit num_ctx 8192 next to the
    # tool schemas. Raise it only together with ollama_num_ctx (T2 profile).
    harness_max_top_k: int = 8
    # Eligibility: a chunk is shown only if alpha*cosine + (1-alpha)*bm25_norm
    # reaches min_retrieval_score. This decides WHETHER, never the order.
    min_retrieval_score: float = 0.30
    context_hybrid_alpha: float = 0.65
    # Order among eligible chunks: "weighted" (the sum above; measured best on
    # the recall benchmark) or "rrf" (Reciprocal Rank Fusion, for the A/B on
    # the 3090 with a real embedder - benchmarks/retrieval_recall.py).
    retrieval_fusion: str = "weighted"
    rrf_k: int = 60
    # BM25's top-N eligible hits always get a seat in the result (at the end).
    # The fix for "BM25 cannot promote what the embedder missed".
    bm25_champion_slots: int = 1
    # "exact": score every chunk of the project by cosine (one matrix-vector
    # product; cached per chunk set). "ann": Chroma's approximate HNSW index,
    # which measurably drops true neighbours on near-duplicate corpora.
    vector_search: str = "exact"

    context_token_budget: int = 4096
    context_compression_strategy: str = 'extractive'
    context_memory_decay_rate: float = 0.001
    context_memory_short_term_size: int = 4

    # Cross-encoder re-ordering of the eligible head of document search
    # (bge-reranker-v2-m3, shared with the spreadsheet engine). Off on T1
    # (16 GB / CPU); on for T2 = RTX 3090 (docs/HARDWARE_TIERS.md).
    enable_reranker: bool = False
    rerank_candidates: int = 30

    # --- Spreadsheet Evidence Engine (PROJECT.md Task 1.2) ---
    # Defaults preserve App 1 semantics; engine modules read these via
    # engines/spreadsheet/engine_config.py, never via module-level constants.
    engine_db_path: Path | None = None      # resolved: central_db_path (folded in, 3.1)
    engine_chroma_dir: Path | None = None   # resolved: data_dir/spreadsheet/chroma
    engine_log_dir: Path | None = None      # resolved: data_dir/spreadsheet/logs
    engine_chat_model: str = "qwen2.5:14b"
    engine_reasoning_model: str = "qwen2.5:14b"
    engine_embedding_model: str = "BAAI/bge-m3"
    engine_reranker_model: str = "BAAI/bge-reranker-v2-m3"
    engine_chroma_embedding_mode: str = "bge"   # "bge" | "hash"
    engine_chroma_collection_base: str = "localki_tax_docs"
    # Optional per-sheet ingest row cap (trust repair 2.1). None = ingest fully;
    # sheets above a configured cap are marked INCOMPLETE and queries refuse.
    engine_schema_row_cap: int | None = None
    # Per-sheet formula capture row cap (trust repair 2.4). None = engine
    # default (10000); 0/negative = unlimited. Sheets above the cap keep their
    # full values but get formulas only up to the cap -> PARTIAL in health.
    engine_formula_row_cap: int | None = None
    bge_device: str = "cuda"                    # "cuda" | "cpu"

    # --- OCR (5.3) ---------------------------------------------------------
    # Read-only model assets, NOT user data, so deliberately not under
    # app_home: rebasing RAG_APP_HOME in a test must not hide the weights.
    ocr_model_dir: Path | None = None       # resolved: backend/models/deepdoc
    ocr_min_confidence: float = 0.80        # spec 5.3 §6: the floor, on the MINIMUM word
    ocr_dpi: int = 300
    tesseract_cmd: Path | None = None       # None = rely on PATH

    # --- Audio (5.4) -------------------------------------------------------
    # Same reasoning as the OCR block: read-only assets, not user data.
    asr_model_dir: Path | None = None       # resolved: backend/models/asr
    asr_model_name: str = "large-v3"
    asr_device: str = "auto"                # "auto" | "cuda" | "cpu"
    asr_compute_type: str = ""              # "" = int8_float16 on cuda, int8 on cpu
    asr_language: str = ""                  # "" = detect (spec 5.4 D7)
    asr_beam_size: int = 5
    # A segment below this carries no minute item. It is still indexed as
    # text: the floor decides what may be quoted back at the user, not what was
    # heard.
    asr_min_segment_confidence: float = 0.55

    # --- Learning layer (5.5) ----------------------------------------------
    # Confidence in this package is a COUNT, never a score (spec D6). Below
    # this many confirmed observations there is no proposal at all — not a
    # weaker one.
    learn_min_observations: int = 3
    # The learned block competes with the tool schemas for num_ctx, and an
    # unbounded memory degrades the harness gradually and invisibly. Both caps
    # refuse rather than truncate (D9).
    learn_max_preferences: int = 12
    learn_max_preference_chars: int = 1200

    # --- DATEV export (5.7a) -------------------------------------------------
    # DATEV's own CSV validation program, if it has been installed from the
    # developer portal. Absent means the strongest acceptance criterion SKIPS
    # loudly rather than silently passing (spec 5.7a §6 A11).
    datev_validator_path: Path | None = None

    @model_validator(mode="after")
    def _resolve_storage_paths(self):
        if self.data_dir is None:
            self.data_dir = self.app_home / "data"
        if self.chroma_dir is None:
            self.chroma_dir = self.app_home / "chroma"
        if self.central_db_path is None:
            self.central_db_path = self.data_dir / "localki.sqlite3"
        engine_root = self.data_dir / "spreadsheet"
        if self.engine_db_path is None:
            self.engine_db_path = self.central_db_path
        if self.engine_chroma_dir is None:
            self.engine_chroma_dir = engine_root / "chroma"
        if self.engine_log_dir is None:
            self.engine_log_dir = engine_root / "logs"
        if self.ocr_model_dir is None:
            self.ocr_model_dir = Path(__file__).resolve().parents[2] / "models" / "deepdoc"
        if self.asr_model_dir is None:
            self.asr_model_dir = Path(__file__).resolve().parents[2] / "models" / "asr"
        return self

    def ensure_dirs(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.chroma_dir.mkdir(parents=True, exist_ok=True)
        self.engine_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.engine_chroma_dir.mkdir(parents=True, exist_ok=True)
        self.engine_log_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
settings.ensure_dirs()
