from __future__ import annotations
from pathlib import Path

import chromadb
from chromadb.config import Settings as ChromaSettings

from core.ai_core.memory.embeddings import OllamaEmbeddingClient


_HELP_FAQ: list[dict[str, str]] = [
    {
        "q": "How do I compare two documents?",
        "a": "Go to the Compare tab in the sidebar. Select two documents from the current workspace. Click Run Comparison. A deviation report will stream into the main area with numbered differences and critical flags.",
    },
    {
        "q": "How do I upload a file or ingest documents?",
        "a": "Open the workspace in the sidebar, click the Upload button or drag files into the document list. Supported formats: PDF, DOCX, TXT, Markdown (.md), EPUB, PPTX, HTML/HTM, JPG/JPEG/PNG/TIFF/TIF/BMP/WEBP (image OCR), MP3/WAV/M4A/OGG/FLAC (audio transcription). For images, Tesseract must be installed. For audio, ffmpeg must be installed.",
    },
    {
        "q": "What file types can I upload?",
        "a": "PDF, DOCX, TXT, Markdown (.md), EPUB, PPTX, HTML, HTM, JPG, JPEG, PNG, TIFF, TIF, BMP, WEBP, MP3, WAV, M4A, OGG, FLAC. For image OCR, Tesseract must be installed. For audio transcription, ffmpeg must be installed.",
    },
    {
        "q": "How do I export an answer to PDF or Word?",
        "a": "Click the PDF or Word button below any assistant answer in the Export panel. A save dialog opens. The exported file includes the Mandant name and date automatically in the header.",
    },
    {
        "q": "Why is my file showing a tmp path in the name?",
        "a": "This was a bug fixed in Phase 3.5. If you still see tmp filenames, delete the document and re-ingest it from the document list.",
    },
    {
        "q": "How do I create a new workspace or Mandant?",
        "a": "Click the plus button or 'Neuer Mandant' button in the sidebar. Enter the Mandant name. The workspace is created immediately and you can start uploading documents.",
    },
    {
        "q": "How do I delete a document?",
        "a": "In the document list inside a workspace, click the trash icon next to any document. The document and all its chunks are permanently removed from the knowledge base.",
    },
    {
        "q": "How do I set up folder watching for automatic ingestion?",
        "a": "In the workspace settings, add a folder path to the watchlist. The watcher service monitors that folder and automatically ingests new files as they appear. A Windows notification appears when new documents are processed.",
    },
    {
        "q": "What is the source panel and how do I use it?",
        "a": "After every answer, source chips appear below the response. Click any source chip to open the source detail panel showing the exact text chunk used, its document name, page number, and category. Click 'Open Original' to open the source file at the correct page.",
    },
    {
        "q": "How does the deviation detection work?",
        "a": "In the Compare tab, select two documents (e.g. last year and current year balance sheet). Click Run Comparison. The system finds numerical differences, structural changes, and content deviations. Critical differences are flagged with [KRITISCH], items to review with [PRÜFEN].",
    },
    {
        "q": "What models does the application use?",
        "a": "Chat and reasoning: qwen2.5:14b via Ollama running locally. Embeddings: nomic-embed-text via Ollama. All processing is local — no data leaves your machine.",
    },
    {
        "q": "How do I get a document summary or overview?",
        "a": "Type 'summarize', 'Zusammenfassung', 'Überblick', or 'what is this about' in the chat. The system uses a pre-built TextRank summary to give you a coherent document overview instantly.",
    },
]


class HelpKnowledgeBase:
    def __init__(self, chroma_dir: Path, embeddings: OllamaEmbeddingClient):
        self._embeddings = embeddings
        self._client = chromadb.PersistentClient(
            path=str(chroma_dir),
            settings=ChromaSettings(anonymized_telemetry=False),
        )
        self._collection = self._client.get_or_create_collection(
            name="help_kb",
            metadata={"hnsw:space": "cosine"},
        )
        self._seeded = False

    def _seed(self) -> None:
        if self._collection.count() > 0:
            self._seeded = True
            return
        texts = [f"{item['q']} {item['a']}" for item in _HELP_FAQ]
        try:
            vectors = self._embeddings.embed_texts(texts)
        except Exception:
            return  # Ollama not ready — skip seeding silently
        ids = [f"help:{i}" for i in range(len(_HELP_FAQ))]
        metadatas = [{"question": item["q"]} for item in _HELP_FAQ]
        self._collection.upsert(
            ids=ids,
            documents=[item["a"] for item in _HELP_FAQ],
            embeddings=vectors,
            metadatas=metadatas,
        )
        self._seeded = True

    def query(self, question: str, top_k: int = 3) -> str:
        if not self._seeded:
            self._seed()
        if self._collection.count() == 0:
            return "I can answer questions about the documents in your workspace. Please ask a specific question about your uploaded files."
        try:
            qvec = self._embeddings.embed_query(question)
            result = self._collection.query(
                query_embeddings=[qvec],
                n_results=min(top_k, self._collection.count()),
                include=["documents", "distances"],
            )
            docs = result.get("documents", [[]])[0]
            dists = result.get("distances", [[]])[0]
            if not docs:
                return "I can help with questions about your documents or how to use the application."
            # Return the closest match if it's actually close enough
            if dists[0] < 0.6:
                return docs[0]
            # Otherwise combine the top results
            return " ".join(docs[:2])
        except Exception:
            return "I can help with questions about your documents or how to use the application."
