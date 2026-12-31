from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
UTC = timezone.utc
from pathlib import Path
from uuid import uuid4

from app.core.config import settings
from core.ai_core.memory.chunking import ChunkingConfig, TextChunker, prefix_chunk, chunk_by_structure
from core.ai_core.memory.document_loader import DocumentLoader, SupportedDocumentType, SUPPORTED_SUFFIXES, get_last_docling_result
from core.ai_core.memory.embeddings import OllamaEmbeddingClient
from core.ai_core.memory.vector_store import ChromaVectorStore
from core.ai_core.memory.textrank import build_textrank_summary
from core.query_rewriter import expand_query, fold_tokens



def _flatten_section_tree(section_tree) -> list[tuple[str, set[str]]]:
    """Return [(heading, content_word_set)] in DFS order from a SectionNode tree."""
    result: list[tuple[str, set[str]]] = []
    def _walk(nodes):
        for node in nodes:
            words = set(node.content.lower().split()) if node.content else set()
            result.append((node.heading, words))
            _walk(node.children)
    _walk(section_tree)
    return result


def _find_section_for_chunk(chunk: str, lookup: list[tuple[str, set[str]]]) -> str:
    """Return the heading of the section whose content best overlaps with chunk."""
    if not lookup:
        return ""
    chunk_words = set(chunk.lower().split())
    if not chunk_words:
        return lookup[0][0]
    best_heading, best_overlap = "", 0
    for heading, section_words in lookup:
        overlap = len(chunk_words & section_words)
        if overlap > best_overlap:
            best_overlap, best_heading = overlap, heading
    return best_heading if best_overlap > 0 else lookup[0][0]


def _build_chunk_prefix(filename: str, section_heading: str, page_number: int, project_name: str) -> str:
    """Build the contextual prefix string in supplement-specified format."""
    parts = [f"Dokument: {filename}"]
    if section_heading:
        parts.append(f"Abschnitt: {section_heading}")
    if page_number > 0:
        parts.append(f"Seite: {page_number}")
    if project_name:
        parts.append(f"Mandant: {project_name}")
    return "[" + " | ".join(parts) + "]"


logger = logging.getLogger(__name__)


def _default_reranker(query: str, texts: list[str]) -> list[float]:
    """The engine's bge-reranker-v2-m3 singleton: one copy in VRAM for both
    the spreadsheet engine and document search. Raises when CUDA is not ready
    (engine_config.require_local_transformer_runtime), which _rerank turns
    into the fused order."""
    from engines.spreadsheet.answerer import get_reranker_model
    model = get_reranker_model()
    return [float(score) for score in model.predict([(query, text) for text in texts])]


# Near-duplicate threshold for the result list. Was the default argument of
# _jaccard_dedup; named because it is a retrieval parameter.
_DEDUP_THRESHOLD = 0.85
# Every figure-like token, in order: amounts, years, account numbers, dates.
_NUMBERS_RE = re.compile(r"\d+(?:[.,]\d+)*")


class KnowledgeService:
    def __init__(
        self,
        data_dir: Path,
        chroma_dir: Path,
        ollama_base_url: str,
        embedding_model: str,
        # None = take the configured value. These used to carry their own
        # literals, and max_chunk_chars still defaulted to 6000 — the exact
        # value the 2026-07-30 audit removed for silently dropping chunk tails
        # at embed time. Only services.py passes them, so the stale default was
        # one direct construction away from reinstating the defect.
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
        min_chunk_size: int | None = None,
        max_chunk_chars: int | None = None,
        # Anything with embed_texts/embed_query. None = the Ollama client.
        # Injectable so the recall benchmark can drive the REAL search path
        # on a machine with no embedder (benchmarks/retrieval_recall.py).
        embedding_client=None,
        # (query, texts) -> scores. None = the engine's bge-reranker-v2-m3,
        # loaded lazily and only when settings.enable_reranker is on.
        reranker=None,
    ):
        self.data_dir = data_dir
        self.registry_dir = data_dir / "knowledge_registry"
        self.registry_dir.mkdir(parents=True, exist_ok=True)
        overrides = {
            key: value
            for key, value in (
                ("chunk_size", chunk_size),
                ("chunk_overlap", chunk_overlap),
                ("min_chunk_size", min_chunk_size),
                ("max_chunk_chars", max_chunk_chars),
            )
            if value is not None
        }
        self.chunker = TextChunker(ChunkingConfig(**overrides))
        self.embeddings = embedding_client or OllamaEmbeddingClient(
            base_url=ollama_base_url, model=embedding_model)
        self.reranker = reranker
        self.vector_store = ChromaVectorStore(persist_dir=chroma_dir)
        # project_id -> {fingerprint, bm25, chunks, matrix}; see _project_index.
        self._bm25_cache: dict[str, tuple] = {}
        self._observer = None
        self._watched_project: str | None = None
        self._watched_folder: Path | None = None

    # ── ingest ──────────────────────────────────────────────────────────────

    def _extract_page_from_chunk(self, chunk_text: str) -> tuple[str, int]:
        """Remove [PAGE:N] marker from chunk text. Return (clean_text, page_number).
        Returns -1 as page_number if no marker found.
        """
        match = re.search(r"\[PAGE:(\d+)\]", chunk_text)
        if match:
            page_num = int(match.group(1))
            clean = re.sub(r"\[PAGE:\d+\]", "", chunk_text).strip()
            return clean, page_num
        return chunk_text, -1

    def _file_hash(self, file_path: Path) -> str:
        """Compute SHA-256 hash of file contents. Used for deduplication."""
        sha = hashlib.sha256()
        with open(file_path, "rb") as f:
            for block in iter(lambda: f.read(65536), b""):
                sha.update(block)
        return sha.hexdigest()

    def _hash_exists(self, project_id: str, file_hash: str) -> str | None:
        """Return existing document_id if this hash is already in the registry, else None."""
        registry = self._load_registry(self._registry_path(project_id))
        for doc_id, record in registry.items():
            if record.get("file_hash") == file_hash:
                return doc_id
        return None

    def ingest_file(
        self,
        project_id: str,
        file_path: Path,
        tags: list[str] | None = None,
        metadata: dict | None = None,
        original_filename: str | None = None,
    ) -> dict:
        file_hash = self._file_hash(file_path)
        existing_id = self._hash_exists(project_id, file_hash)
        if existing_id:
            return {
                "status": "skipped",
                "reason": "duplicate",
                "document_id": existing_id,
                "filename": file_path.name,
                "file_hash": file_hash,
            }

        meta = metadata or {}
        file_type, text = DocumentLoader.load(file_path)
        docling_result = get_last_docling_result()
        if not text.strip():
            raise ValueError(f"no extractable text in {file_path.name}")

        if file_type in ("image", "audio"):
            chunker = TextChunker(ChunkingConfig(
                chunk_size=800,
                chunk_overlap=100,
                min_chunk_size=50,
                max_chunk_chars=self.chunker.config.max_chunk_chars,
            ))
            structured_chunks = None
        else:
            chunker = self.chunker
            # S-03: structure-guided chunking when DoclingResult has a section tree
            if docling_result and docling_result.section_tree:
                structured_chunks = chunk_by_structure(
                    docling_result.section_tree, docling_result.tables, chunker.config
                )
            else:
                structured_chunks = None

        if structured_chunks is not None:
            chunks = [sc.text for sc in structured_chunks]
        else:
            chunks = chunker.chunk(text)
        if not chunks:
            raise ValueError(f"chunking yielded nothing for {file_path.name}")

        tags = [t.strip() for t in (tags or []) if t.strip()]
        now = datetime.now(UTC)
        document_id = uuid4().hex

        # S-04: extract figures to disk now that document_id is known
        section_figures: dict[str, list[str]] = {}
        if docling_result is not None:
            try:
                from core.ai_core.memory.docling_ingestor import extract_figures_to_disk
                figures_dir = settings.data_dir.parent / "figures" / project_id / document_id
                section_figures = extract_figures_to_disk(figures_dir)
            except Exception as _fe:
                import logging as _log
                _log.getLogger(__name__).warning("Figure extraction failed for %s: %s", file_path.name, _fe)

        registry_path = self._registry_path(project_id)
        registry = self._load_registry(registry_path)

        try:
            file_modified_at = datetime.fromtimestamp(
                os.path.getmtime(file_path), tz=UTC
            ).isoformat()
        except Exception:
            file_modified_at = ""

        display_name = original_filename or file_path.name
        doc_record = {
            "document_id": document_id,
            "file_hash": file_hash,
            "project_id": project_id,
            "filename": display_name,
            "source_path": str(file_path),
            "file_type": file_type,
            "tags": tags,
            "chunk_count": len(chunks),
            "created_at": now.isoformat(),
            "file_modified_at": file_modified_at,
            "client_id": meta.get("client_id", ""),
            "fiscal_year": meta.get("fiscal_year", ""),
            "doc_category": meta.get("doc_category", ""),
            "notes": meta.get("notes", ""),
        }

        # S-02/S-03: section heading source depends on which path was taken
        # Structured path (S-03): heading comes directly from StructuredChunk
        # Plain path fallback: derive via word-overlap from Docling section tree
        section_lookup = [] if structured_chunks is not None else (
            _flatten_section_tree(docling_result.section_tree)
            if docling_result and docling_result.section_tree else []
        )
        project_name = self._get_project_name(project_id)

        chunk_ids: list[str] = []
        clean_texts: list[str] = []
        embed_texts: list[str] = []
        metadatas: list[dict] = []
        for idx, chunk_text in enumerate(chunks):
            clean_text, page_num = self._extract_page_from_chunk(chunk_text)
            chunk_id = f"{document_id}:{idx}"
            chunk_ids.append(chunk_id)
            clean_texts.append(clean_text)

            # S-03: pull structured metadata when available
            if structured_chunks is not None:
                sc = structured_chunks[idx]
                section_heading = sc.section_heading
                is_table = 1 if sc.is_table else 0
                actual_figs = section_figures.get(section_heading, [])
                figure_paths_str = ",".join(
                    f"{project_id}/{document_id}/{fn}" for fn in actual_figs
                ) if actual_figs else ""
            else:
                section_heading = _find_section_for_chunk(clean_text, section_lookup) if section_lookup else ""
                is_table = 0
                figure_paths_str = ""

            chunk_prefix = _build_chunk_prefix(display_name, section_heading, page_num, project_name)
            embed_texts.append(prefix_chunk(clean_text, chunk_prefix))

            metadatas.append({
                "project_id": project_id,
                "document_id": document_id,
                "filename": display_name,
                "source_path": str(file_path),
                "chunk_index": idx,
                "file_type": file_type,
                "tags": ",".join(tags) if tags else "",
                "page_number": page_num,
                "client_id": meta.get("client_id", ""),
                "fiscal_year": meta.get("fiscal_year", ""),
                "doc_category": meta.get("doc_category", ""),
                "is_summary": 0,
                "chunk_prefix": chunk_prefix,
                "section_heading": section_heading,
                "is_table": is_table,
                "figure_paths": figure_paths_str,
            })

        vectors = self.embeddings.embed_texts(embed_texts)
        self.vector_store.upsert(
            ids=chunk_ids, documents=clean_texts,
            embeddings=vectors, metadatas=metadatas,
        )

        # Build TextRank summary chunk (Document Mode support)
        try:
            summary_text = build_textrank_summary(text, num_sentences=8)
            if summary_text.strip():
                max_chars = self.chunker.config.max_chunk_chars
                if len(summary_text) > max_chars:
                    cut = summary_text.rfind(' ', 0, max_chars)
                    summary_text = summary_text[:cut if cut > 0 else max_chars].strip()
                summary_vec = self.embeddings.embed_texts([summary_text])
                self.vector_store.upsert(
                    ids=[f"{document_id}:summary"],
                    documents=[summary_text],
                    embeddings=summary_vec,
                    metadatas=[{
                        "project_id": project_id,
                        "document_id": document_id,
                        "filename": display_name,
                        "source_path": str(file_path),
                        "chunk_index": -1,
                        "file_type": file_type,
                        "tags": ",".join(tags) if tags else "",
                        "page_number": -1,
                        "client_id": meta.get("client_id", ""),
                        "fiscal_year": meta.get("fiscal_year", ""),
                        "doc_category": meta.get("doc_category", ""),
                        "is_summary": 1,
                    }],
                )
        except Exception:
            pass  # summary failure must never break ingest

        # S-04: persist figure metadata to sessions.db
        if section_figures:
            try:
                from core.ai_core.memory.figure_store import save_figure, init_figures_table
                init_figures_table()
                for sec_heading, filenames in section_figures.items():
                    for fn in filenames:
                        try:
                            pg = int(fn.split("_")[1])
                        except Exception:
                            pg = -1
                        save_figure(
                            project_id=project_id,
                            document_id=document_id,
                            figure_path=f"{project_id}/{document_id}/{fn}",
                            page_number=pg,
                            section_heading=sec_heading,
                        )
            except Exception:
                pass  # figure store failure must not break ingest

        registry[document_id] = doc_record
        registry_path.write_text(json.dumps(registry, indent=2), encoding="utf-8")
        self.touch_project(project_id, "last_ingested_at")
        return doc_record

    def ingest_folder(self, project_id: str, folder_path: Path, metadata: dict | None = None) -> list[dict]:
        results = []
        for ext in SUPPORTED_SUFFIXES:
            for file_path in folder_path.glob(f"**/*{ext}"):
                try:
                    result = self.ingest_file(project_id, file_path, metadata=metadata)
                    if result.get("status") == "skipped":
                        results.append({
                            "status": "skipped",
                            "filename": file_path.name,
                            "reason": "duplicate",
                            "document_id": result.get("document_id"),
                        })
                    else:
                        results.append({
                            "status": "ok",
                            "filename": file_path.name,
                            "chunk_count": result.get("chunk_count", 0),
                            "document_id": result.get("document_id"),
                        })
                except Exception as exc:
                    results.append({
                        "status": "error",
                        "filename": file_path.name,
                        "error": str(exc),
                    })
        return results

    # ── query ────────────────────────────────────────────────────────────────

    @staticmethod
    def _bm25_tokens(text: str) -> list[str]:
        """One tokeniser for the corpus and the query, or the match never lands.

        Both sides used ``.lower().split()``, which keeps punctuation glued to
        the word: an SAP column header written ``Prepayments:`` or ``|Prepayments|``
        indexes as a token no query can produce. That is invisible until a
        synonym is supposed to hit exactly such a header (BUG-F03), so the split
        happens on non-word characters.

        It is the synonym map's fold (``query_rewriter.fold_tokens``), for the
        same reason: this corpus writes both ``Grundstuecke`` and ``Grundstücke``
        and inflects everything, while BM25 matches tokens literally. A map entry
        that reads ``Grundstück`` must land on all of them, and folding one side
        only accomplishes nothing.
        """
        return fold_tokens(text)

    @staticmethod
    def _id_fingerprint(ids: list[str]) -> str:
        return hashlib.blake2b("\n".join(sorted(ids)).encode("utf-8"),
                               digest_size=16).hexdigest()

    def _project_index(self, project_id: str) -> dict | None:
        """Everything search needs about one project, cached per chunk set.

        One read of the project's chunks feeds BOTH halves of the search: the
        BM25 index and the embedding matrix for exact vector scoring. Returns
        None for an empty project.

        Cached until the project's id set moves. The key is a fingerprint of
        the chunk ids, read with ``include=[]`` (ids only, cheap). Not a count:
        deleting one document and ingesting another of the same length keeps
        the count and would serve the deleted document's TEXT to the model.
        Every ingest mints fresh ids (document_id is a new uuid4), so any add
        or delete moves the fingerprint, from any process. Remaining blind
        spot, stated rather than implied: a writer that rewrites chunk text
        under an EXISTING id. Nothing in this repo does (reembed_store.py
        re-embeds the stored text unchanged, into a new store).
        """
        where = {"project_id": project_id}
        cache = self.__dict__.setdefault("_bm25_cache", {})
        current = self.vector_store.collection.get(where=where, include=[])
        fingerprint = self._id_fingerprint(current.get("ids") or [])
        cached = cache.get(project_id)
        if cached and cached["fingerprint"] == fingerprint:
            return cached

        from rank_bm25 import BM25Okapi
        try:
            result = self.vector_store.collection.get(
                where=where, include=["documents", "metadatas", "embeddings"],
            )
        except Exception:  # a store that cannot return vectors still gets BM25
            result = self.vector_store.collection.get(
                where=where, include=["documents", "metadatas"],
            )
        docs = result.get("documents") or []
        metas = result.get("metadatas") or []
        ids = result.get("ids") or []
        if not docs:
            cache.pop(project_id, None)
            return None
        chunks = [
            {"id": cid, "text": doc, "meta": meta}
            for cid, doc, meta in zip(ids, docs, metas)
        ]
        index = {
            # Keyed on what was actually read, so a write landing between the
            # two reads is caught by the next search instead of hidden.
            "fingerprint": self._id_fingerprint(ids),
            "bm25": BM25Okapi([self._bm25_tokens(d) for d in docs]),
            "chunks": chunks,
            "matrix": self._unit_matrix(result.get("embeddings"), len(docs)),
        }
        cache[project_id] = index
        return index

    @staticmethod
    def _unit_matrix(embeddings, expected_rows: int):
        """Row-normalised float32 matrix, or None if the store gave no vectors."""
        import numpy as np
        if embeddings is None or len(embeddings) != expected_rows or expected_rows == 0:
            return None
        matrix = np.asarray(embeddings, dtype=np.float32)
        if matrix.ndim != 2:
            return None
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return matrix / norms

    def _build_bm25(self, project_id: str) -> tuple:
        """(bm25_index, chunks) for this project, or (None, []) if it is empty."""
        index = self._project_index(project_id)
        if index is None:
            return None, []
        return index["bm25"], index["chunks"]

    def _exact_vector_candidates(self, project_id: str, query_vec, pool: int,
                                 fiscal_year: str, fiscal_years: list[str] | None,
                                 doc_category: str) -> list[tuple[str, float, dict]] | None:
        """The ``pool`` nearest chunks by EXACT cosine, or None if unavailable.

        Chroma's HNSW index is approximate. Measured on 6,000 chunks shaped
        like a tax corpus (template clusters plus verbatim copies), it returned
        on average 77 % of the true 80 nearest neighbours and 5 % in the worst
        case, and a rebuilt store returned a different set for the same query.
        At this corpus size an exact scan is a single matrix-vector product
        (about a millisecond), so the error-proof option costs nothing.
        """
        import numpy as np
        index = self._project_index(project_id)
        if index is None or index["matrix"] is None:
            return None
        query = np.asarray(query_vec, dtype=np.float32)
        norm = float(np.linalg.norm(query))
        if query.ndim != 1 or norm == 0 or query.shape[0] != index["matrix"].shape[1]:
            return None
        sims = index["matrix"] @ (query / norm)
        chunks = index["chunks"]
        allowed = [
            position for position, chunk in enumerate(chunks)
            if self._meta_matches(chunk["meta"], fiscal_year, fiscal_years, doc_category)
        ]
        allowed.sort(key=lambda position: (-float(sims[position]), chunks[position]["id"]))
        return [
            (chunks[position]["id"], float(sims[position]), chunks[position])
            for position in allowed[:pool]
        ]

    # German + English function words. A query made only of these says nothing
    # about the corpus, so no absence claim may be built on it.
    _STOPWORDS = frozenset("""
        der die das den dem des ein eine einer eines einem einen und oder aber
        ist sind war waren wird werden wurde wurden hat haben hatte hatten
        von vom zu zur zum mit auf fuer für in im an am als auch nicht kein
        keine wie was wann wo wer welche welcher welches bei nach ueber über
        the a an of to in for on and or is are was were be been how what when
        where which who bitte mir mich wir sie ich es sich dass da noch nur
    """.split())

    _MIN_TERM_LEN = 3
    _SNIPPET_CHARS = 160

    def corpus_mentions(self, project_id: str, query: str, limit: int = 5) -> dict:
        """Does this Mandant's corpus mention these terms AT ALL?

        A deterministic sweep over every stored chunk — no embeddings, no
        ranking, no threshold. It exists so a refusal can tell two very
        different things apart: retrieval came back empty, versus the words
        genuinely appear nowhere. ``search`` drops anything under
        ``min_retrieval_score``, so a chunk that literally contains the term
        can be discarded before it is ever seen.

        Returns ``{"terms", "missing", "documents", "corpus_empty"}``.
        Substring matching is deliberate: German compounds mean 'Umsatzsteuer'
        must find 'Umsatzsteuerbescheid', and over-reporting a mention is far
        safer than falsely certifying an absence.
        """
        terms = [
            token for token in
            re.split(r"[^0-9A-Za-zÄÖÜäöüß§/.-]+", (query or "").lower())
            if len(token) >= self._MIN_TERM_LEN and token not in self._STOPWORDS
        ]
        terms = list(dict.fromkeys(terms))

        result = self.vector_store.collection.get(
            where={"project_id": project_id}, include=["documents", "metadatas"]
        )
        documents = result.get("documents") or []
        metadatas = result.get("metadatas") or []
        if not documents:
            return {"terms": terms, "missing": [], "documents": [], "corpus_empty": True}
        if not terms:
            return {"terms": [], "missing": [], "documents": [], "corpus_empty": False}

        found: dict[str, dict] = {}
        seen_terms: set[str] = set()
        for text, meta in zip(documents, metadatas):
            lowered = (text or "").lower()
            hits = [term for term in terms if term in lowered]
            if not hits:
                continue
            seen_terms.update(hits)
            # The filename, never document_id — that is a UUID, and telling
            # The user her terms appear in "d34da75d3faf..." is noise that makes
            # the whole message read as broken.
            meta = meta or {}
            name = meta.get("filename") or meta.get("document_id") or "(unbekannt)"
            entry = found.setdefault(name, {"document_id": name, "terms": [], "snippet": ""})
            for term in hits:
                if term not in entry["terms"]:
                    entry["terms"].append(term)
            if not entry["snippet"]:
                start = max(0, lowered.find(hits[0]) - 40)
                entry["snippet"] = " ".join(
                    (text or "")[start:start + self._SNIPPET_CHARS].split()
                )

        return {
            "terms": terms,
            "missing": [term for term in terms if term not in seen_terms],
            "documents": list(found.values())[:limit],
            "corpus_empty": False,
        }

    def lookup_literal(self, project_id: str, phrase: str, limit: int = 3,
                       exclude_texts: set[str] | None = None) -> list[dict]:
        """Chunks that literally contain ``phrase``, target-first.

        Resolving a pointer like "Anlage 2" is a lookup, not a similarity
        question: the target either says those words or it does not, and an
        embedding would cheerfully return the nearest annex instead of the
        one that was cited. Wrong annex is worse than no annex.

        Two refinements, both from running it against a real store rather than
        a fixture: the passage doing the citing must be excluded, or a
        reference resolves to itself and the "resolution" restates what the
        caller already had; and matches are ordered by where the phrase sits,
        because a target labels itself at the start ("Anlage 2: Aufstellung…")
        while a citation mentions it mid-sentence.
        """
        needle = " ".join((phrase or "").lower().split())
        if not needle:
            return []
        skip = {" ".join((t or "").split()) for t in (exclude_texts or set())}
        result = self.vector_store.collection.get(
            where={"project_id": project_id}, include=["documents", "metadatas"]
        )
        documents = result.get("documents") or []
        metadatas = result.get("metadatas") or []

        scored: list[tuple[int, dict]] = []
        for text, meta in zip(documents, metadatas):
            normalised = " ".join((text or "").split())
            if normalised in skip:
                continue
            lowered = normalised.lower()
            position = lowered.find(needle)
            if position < 0:
                continue
            meta = meta or {}
            scored.append((position, {
                "filename": meta.get("filename") or meta.get("document_id") or "(unbekannt)",
                "page_number": meta.get("page_number", -1),
                "text": text or "",
            }))

        scored.sort(key=lambda item: item[0])
        return [entry for _, entry in scored[:limit]]

    def search(self, project_id: str, query: str, top_k: int = 5,
               fiscal_year: str = "", doc_category: str = "",
               fiscal_years: list[str] | None = None) -> list[dict]:
        if self.vector_store.count() == 0:
            return []

        # --- Vector search with optional metadata pre-filtering ---
        # BUG-F03: the expansion has to reach BOTH halves of the fusion. The
        # embedding half was already expanded; BM25 — the half that matches a
        # literal English column header — was scoring the raw question, so
        # "Vorauszahlungen" could never reach "prepayments".
        expanded_query = expand_query(query)
        query_vec = self.embeddings.embed_query(expanded_query)
        filters = []
        if fiscal_years:
            filters.append({"fiscal_year": {"$in": fiscal_years}})
        elif fiscal_year:
            filters.append({"fiscal_year": fiscal_year})
        if doc_category:
            filters.append({"doc_category": doc_category})
        where_filter = {"$and": [{"project_id": project_id}] + filters} if filters else {"project_id": project_id}
        pool = max(settings.retrieval_candidate_pool, top_k * 2)

        # Identity comes from the store's own ids on BOTH halves. Rebuilding it
        # from metadata here gave the TextRank summary chunk two identities —
        # stored as "<doc>:summary", rebuilt as "<doc>:-1" — so its vector and
        # BM25 halves never fused and the same text could take two slots.
        vec_scores: dict[str, dict] = {}
        vec_ranked: list[str] = []
        exact = None
        if settings.vector_search == "exact":
            exact = self._exact_vector_candidates(
                project_id, query_vec, pool, fiscal_year, fiscal_years, doc_category)
        if exact is not None:
            for cid, similarity, chunk in exact:
                vec_scores[cid] = {"score": round(similarity, 4),
                                   "text": chunk["text"], "meta": chunk["meta"]}
                vec_ranked.append(cid)
        else:
            vec_result = self.vector_store.query(
                query_embedding=query_vec,
                project_id=project_id,
                top_k=pool,
                where=where_filter,
            )
            vec_docs = vec_result.get("documents", [[]])[0]
            vec_metas = vec_result.get("metadatas", [[]])[0]
            vec_dists = vec_result.get("distances", [[]])[0]
            vec_ids = (vec_result.get("ids") or [[]])[0] or [None] * len(vec_docs)
            for chunk_id, text, meta, dist in zip(vec_ids, vec_docs, vec_metas, vec_dists):
                cid = chunk_id or f"{meta['document_id']}:{meta['chunk_index']}"
                vec_scores[cid] = {"score": round(1.0 - float(dist), 4), "text": text, "meta": meta}
                vec_ranked.append(cid)

        # --- BM25 search ---
        # Over the SAME slice of the corpus the vector half was allowed to see.
        # The vector half was pre-filtered by fiscal year / category; BM25 used
        # to score the whole project, so a filtered search could still return
        # another year's chunk through the BM25 half.
        bm25, all_chunks = self._build_bm25(project_id)
        bm25_scores: dict[str, float] = {}
        if bm25:
            tokens = self._bm25_tokens(expanded_query)
            raw_scores = bm25.get_scores(tokens)
            in_slice = {
                chunk["id"]: float(score)
                for chunk, score in zip(all_chunks, raw_scores)
                if score > 0 and self._meta_matches(chunk["meta"], fiscal_year,
                                                    fiscal_years, doc_category)
            }
            # Normalised within the slice, so the best match the caller is
            # allowed to see scores 1.0 exactly as it did before filtering.
            max_score = max(in_slice.values(), default=0.0) or 1.0
            bm25_scores = {cid: score / max_score for cid, score in in_slice.items()}
        bm25_ranked = sorted(bm25_scores, key=lambda cid: (-bm25_scores[cid], cid))

        # --- Eligibility: the weighted score, unchanged ---
        # It decides WHETHER a chunk may be shown at all, so "nothing relevant"
        # still comes back empty and the harness still runs the absence proof.
        alpha = settings.context_hybrid_alpha
        weighted: dict[str, float] = {}
        for cid in set(vec_scores) | set(bm25_scores):
            vs = vec_scores.get(cid, {}).get("score", 0)
            weighted[cid] = alpha * vs + (1 - alpha) * bm25_scores.get(cid, 0)
        eligible = {cid for cid, value in weighted.items()
                    if value >= settings.min_retrieval_score}

        # --- Order among eligible chunks, ties broken by id ---
        # Default "weighted": the measured winner on the recall benchmark (MRR
        # 0.822 vs 0.718 for RRF k=60; equal recall). RRF stays selectable for
        # the A/B on the 3090 with a real embedder. The id tie-break makes the
        # order a function of the query alone; it used to follow set iteration
        # order, which Python randomises per process, so the same question
        # could return different hits after a restart.
        if settings.retrieval_fusion == "rrf":
            fused = self._rrf(vec_ranked, bm25_ranked, settings.rrf_k)
        else:
            fused = weighted
        order = sorted(eligible, key=lambda cid: (-fused.get(cid, 0.0),
                                                  -weighted[cid], cid))
        # The best exact-word matches keep a seat. Neither fusion lets a chunk
        # only BM25 found beat chunks BOTH halves like: the weighted sum caps
        # it at 1-alpha = 0.35, and RRF gives it one vote against two. That is
        # exactly the chunk an embedder cannot see - an account number, an SAP
        # header - so on the benchmark 43 % of account questions lost their
        # answer even though it was BM25's first hit. A guaranteed seat, not a
        # promotion: the champion enters at the END of the take.
        champions = [cid for cid in bm25_ranked[:settings.bm25_champion_slots]
                     if cid in eligible]

        # --- Build result list ---
        # Dedup happens DURING the take, not after it: see _dedup_take.
        chunk_by_id = {c["id"]: c for c in all_chunks}

        def candidate(cid: str) -> dict | None:
            if cid in vec_scores:
                entry = vec_scores[cid]
            else:
                chunk = chunk_by_id.get(cid)
                if not chunk:
                    return None
                entry = {"text": chunk["text"], "meta": chunk["meta"]}
            meta = entry["meta"]
            return {
                "chunk_id": cid,
                "document_id": meta["document_id"],
                "filename": meta["filename"],
                "source_path": meta["source_path"],
                "score": round(weighted[cid], 4),
                "text": entry["text"],
                "file_type": meta.get("file_type", ""),
                "page_number": meta.get("page_number", -1),
                "client_id": meta.get("client_id", ""),
                "fiscal_year": meta.get("fiscal_year", ""),
                "doc_category": meta.get("doc_category", ""),
                "figure_paths": meta.get("figure_paths", ""),
            }

        ranked_candidates = [hit for hit in map(candidate, order) if hit]
        if settings.enable_reranker:
            ranked_candidates = self._rerank(query, ranked_candidates)
        kept = self._dedup_take(ranked_candidates, top_k, _DEDUP_THRESHOLD)
        return self._seat_champions(kept, [hit for hit in map(candidate, champions) if hit],
                                    top_k, _DEDUP_THRESHOLD)

    def _rerank(self, query: str, candidates: list[dict]) -> list[dict]:
        """Re-order the head of the ELIGIBLE list with a cross-encoder.

        It only ever re-orders: it cannot add a chunk that failed the
        eligibility floor, and the BM25 champion is seated after it, so the
        reranker can neither invent relevance nor drop the exact-word match.
        It reads question and chunk together, which is what tells
        "Umsatzerloese 2023" from its 2022 twin better than two independent
        vectors can. A failure falls back to the fused order and says so in
        the log once - never silently, and never by failing the search.
        """
        limit = max(0, settings.rerank_candidates)
        head, tail = candidates[:limit], candidates[limit:]
        if len(head) < 2:
            return candidates
        scorer = self.__dict__.get("reranker") or _default_reranker
        try:
            scores = [float(score) for score in scorer(query, [hit["text"] for hit in head])]
            if len(scores) != len(head):
                raise ValueError(f"{len(scores)} scores for {len(head)} chunks")
        except Exception as exc:
            if not KnowledgeService.__dict__.get("_rerank_warned"):
                logger.warning("Reranker nicht verfuegbar, Reihenfolge der Suche "
                               "bleibt unveraendert: %s", exc)
                KnowledgeService._rerank_warned = True
            return candidates
        order = sorted(range(len(head)), key=lambda index: (-scores[index], index))
        reranked = []
        for index in order:
            hit = dict(head[index])
            hit["rerank_score"] = round(scores[index], 4)
            reranked.append(hit)
        return reranked + tail

    @staticmethod
    def _seat_champions(kept: list[dict], champions: list[dict], top_k: int,
                        threshold: float) -> list[dict]:
        """Make sure each champion is in the result, displacing the weakest hit.

        A champion already present, or a duplicate of a kept hit, needs no seat.
        Displaced hits are only ever ones that are NOT champions themselves.
        """
        result = list(kept)
        seated: set[str] = set()
        for champion in champions:
            if any(hit["chunk_id"] == champion["chunk_id"] for hit in result):
                seated.add(champion["chunk_id"])
                continue
            if any(KnowledgeService._near_duplicate(champion["text"], hit["text"], threshold)
                   for hit in result):
                continue
            if len(result) < top_k:
                result.append(champion)
            else:
                for position in range(len(result) - 1, -1, -1):
                    if result[position]["chunk_id"] not in seated:
                        result[position:] = result[position + 1:] + [champion]
                        break
                else:
                    continue
            seated.add(champion["chunk_id"])
        return result

    @staticmethod
    def _rrf(vec_ranked: list[str], bm25_ranked: list[str], k: int) -> dict[str, float]:
        """Reciprocal Rank Fusion: sum of 1/(k + rank) over both rankings.

        Unsupervised and scale-free, which is why it is the safe default when
        there is no labelled set to tune a weighted sum on (Elastic's hybrid
        study: a convex combination only wins after ~40 annotated queries, and
        its best weight moves with the model). k=60 is the usual default.
        """
        fused: dict[str, float] = {}
        for ranking in (vec_ranked, bm25_ranked):
            for rank, cid in enumerate(ranking, start=1):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (k + rank)
        return fused

    @staticmethod
    def _meta_matches(meta: dict, fiscal_year: str, fiscal_years: list[str] | None,
                      doc_category: str) -> bool:
        """The vector half's where-filter, applied to a BM25 candidate."""
        meta = meta or {}
        if fiscal_years:
            if meta.get("fiscal_year") not in fiscal_years:
                return False
        elif fiscal_year and meta.get("fiscal_year") != fiscal_year:
            return False
        if doc_category and meta.get("doc_category") != doc_category:
            return False
        return True

    @staticmethod
    def _jaccard(text_a: str, text_b: str) -> float:
        """Token-set Jaccard similarity between two strings."""
        a = set(text_a.lower().split())
        b = set(text_b.lower().split())
        if not a or not b:
            return 0.0
        return len(a & b) / len(a | b)

    @staticmethod
    def _near_duplicate(text_a: str, text_b: str, threshold: float) -> bool:
        """Two chunks say the same thing: same words AND the same figures.

        Plain token Jaccard calls a Lagebericht paragraph from 2022 and its
        2023 twin duplicates (~0.9: the prose is boilerplate, only the figures
        move), and dedup keeps the higher-ranked one. When the wrong year
        outranks the right one, the correct chunk is the one deleted, and
        nothing downstream can bring it back. In a tax corpus two chunks with
        different figures are different facts, never duplicates.
        """
        if _NUMBERS_RE.findall(text_a) != _NUMBERS_RE.findall(text_b):
            return False
        return KnowledgeService._jaccard(text_a, text_b) >= threshold

    @staticmethod
    def _dedup_take(ranked: list[dict], top_k: int, threshold: float) -> list[dict]:
        """Take the first ``top_k`` non-duplicate hits, backfilling from deeper.

        The old order - truncate to top_k, THEN dedup - returned fewer chunks
        than the caller asked for whenever the head of the ranking held copies
        (the same table filed as Entwurf and Endfassung): measured on the
        recall benchmark, 52 % of questions were answered with fewer than the
        5 chunks requested, and nobody was told.
        """
        kept: list[dict] = []
        for hit in ranked:
            if len(kept) >= top_k:
                break
            if any(KnowledgeService._near_duplicate(hit["text"], k["text"], threshold)
                   for k in kept):
                continue
            kept.append(hit)
        return kept

    # ── projects ─────────────────────────────────────────────────────────────

    def list_projects(self) -> list[dict]:
        """Return all projects from the projects index file."""
        index_path = self.data_dir / "projects.json"
        if not index_path.exists():
            return []
        return list(json.loads(index_path.read_text(encoding="utf-8")).values())

    def create_project(self, project_id: str, name: str, description: str = "", steuernummer: str = "") -> dict:
        index_path = self.data_dir / "projects.json"
        index = {}
        if index_path.exists():
            index = json.loads(index_path.read_text(encoding="utf-8"))
        record = {
            "project_id": project_id,
            "name": name,
            "description": description,
            "steuernummer": steuernummer,
            "created_at": datetime.now(UTC).isoformat(),
        }
        index[project_id] = record
        index_path.write_text(json.dumps(index, indent=2), encoding="utf-8")
        return record

    def touch_project(self, project_id: str, field: str) -> None:
        try:
            index_path = self.data_dir / "projects.json"
            if not index_path.exists():
                return
            index = json.loads(index_path.read_text(encoding="utf-8"))
            if project_id not in index:
                return
            index[project_id][field] = datetime.now(UTC).isoformat()
            index_path.write_text(json.dumps(index, indent=2), encoding="utf-8")
        except Exception:
            pass

    def delete_project(self, project_id: str) -> None:
        registry = self._load_registry(self._registry_path(project_id))
        for doc_id in registry:
            self.vector_store.delete_document(project_id=project_id, document_id=doc_id)
        import shutil
        project_dir = self.registry_dir / project_id
        if project_dir.exists():
            shutil.rmtree(project_dir)
        index_path = self.data_dir / "projects.json"
        if index_path.exists():
            index = json.loads(index_path.read_text(encoding="utf-8"))
            index.pop(project_id, None)
            index_path.write_text(json.dumps(index, indent=2), encoding="utf-8")

    def get_document_chunks(self, project_id: str, document_id: str) -> list[str]:
        """Retrieve all chunks for a specific document in order."""
        result = self.vector_store.collection.get(
            where={"$and": [
                {"project_id": project_id},
                {"document_id": document_id},
            ]},
            include=["documents", "metadatas"],
        )
        docs = result.get("documents", [])
        metas = result.get("metadatas", [])
        if not docs:
            return []
        pairs = sorted(zip(metas, docs), key=lambda x: x[0].get("chunk_index", 0))
        return [doc for _, doc in pairs]

    def get_summary_chunks(self, project_id: str) -> list[dict]:
        """Return all TextRank summary chunks for a project (Document Mode)."""
        try:
            result = self.vector_store.collection.get(
                where={"$and": [
                    {"project_id": project_id},
                    {"is_summary": 1},
                ]},
                include=["documents", "metadatas"],
            )
        except Exception:
            return []
        docs = result.get("documents", [])
        metas = result.get("metadatas", [])
        hits = []
        for doc, meta in zip(docs, metas):
            hits.append({
                "chunk_id": f"{meta['document_id']}:summary",
                "document_id": meta["document_id"],
                "filename": meta.get("filename", ""),
                "source_path": meta.get("source_path", ""),
                "score": 1.0,
                "text": doc,
                "file_type": meta.get("file_type", ""),
                "page_number": -1,
                "client_id": meta.get("client_id", ""),
                "fiscal_year": meta.get("fiscal_year", ""),
                "doc_category": meta.get("doc_category", ""),
            })
        return hits

    # ── list / delete ─────────────────────────────────────────────────────────

    def list_documents(self, project_id: str) -> list[dict]:
        return list(self._load_registry(self._registry_path(project_id)).values())

    def delete_document(self, project_id: str, document_id: str) -> bool:
        registry_path = self._registry_path(project_id)
        registry = self._load_registry(registry_path)
        if document_id not in registry:
            return False
        self.vector_store.delete_document(project_id=project_id, document_id=document_id)
        del registry[document_id]
        registry_path.write_text(json.dumps(registry, indent=2), encoding="utf-8")
        return True

    # ── folder watcher ────────────────────────────────────────────────────────

    def start_folder_watch(self, project_id: str, folder_path: Path) -> None:
        """Start watching a folder and auto-ingest new files. Stops any existing watcher first."""
        self.stop_folder_watch()

        from watchdog.observers import Observer
        from watchdog.events import FileSystemEventHandler, FileCreatedEvent

        class Handler(FileSystemEventHandler):
            def __init__(self, svc: KnowledgeService, pid: str):
                self._svc = svc
                self._pid = pid

            def on_created(self, event: FileCreatedEvent):
                if event.is_directory:
                    return
                fp = Path(event.src_path)
                if fp.suffix.lower() in SUPPORTED_SUFFIXES:
                    try:
                        self._svc.ingest_file(self._pid, fp)
                    except Exception:
                        pass

        self._watched_project = project_id
        self._watched_folder = folder_path
        self._observer = Observer()
        self._observer.schedule(Handler(self, project_id), str(folder_path), recursive=True)
        self._observer.start()

    def stop_folder_watch(self) -> None:
        """Stop the current folder watcher if one is running."""
        observer = getattr(self, "_observer", None)
        if observer is not None:
            try:
                observer.stop()
                observer.join(timeout=2)
            except Exception:
                pass
            self._observer = None
            self._watched_project = None
            self._watched_folder = None

    # ── helpers ───────────────────────────────────────────────────────────────

    def _get_project_name(self, project_id: str) -> str:
        index_path = self.data_dir / "projects.json"
        if index_path.exists():
            try:
                index = json.loads(index_path.read_text(encoding="utf-8"))
                return index.get(project_id, {}).get("name", project_id)
            except Exception:
                pass
        return project_id

    def _registry_path(self, project_id: str) -> Path:
        project_dir = self.registry_dir / project_id
        project_dir.mkdir(parents=True, exist_ok=True)
        return project_dir / "documents.json"

    def _load_registry(self, path: Path) -> dict:
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))
