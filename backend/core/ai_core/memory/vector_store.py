from __future__ import annotations
from pathlib import Path
import chromadb
from chromadb.config import Settings as ChromaSettings


class ChromaVectorStore:
    def __init__(self, persist_dir: Path, collection_name: str = "knowledge_chunks"):
        self.client = chromadb.PersistentClient(
            path=str(persist_dir),
            settings=ChromaSettings(anonymized_telemetry=False),
        )
        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def upsert(self, ids: list[str], documents: list[str],
               embeddings: list[list[float]], metadatas: list[dict]) -> None:
        self.collection.upsert(
            ids=ids, documents=documents,
            embeddings=embeddings, metadatas=metadatas,
        )

    def query(self, query_embedding: list[float], project_id: str,
              top_k: int, where: dict | None = None) -> dict:
        effective_where = where if where is not None else {"project_id": project_id}
        return self.collection.query(
            query_embeddings=[query_embedding],
            n_results=min(top_k, max(1, self.collection.count())),
            where=effective_where,
            include=["documents", "metadatas", "distances"],
        )

    def delete_document(self, project_id: str, document_id: str) -> None:
        self.collection.delete(
            where={"$and": [{"project_id": project_id}, {"document_id": document_id}]}
        )

    def count(self) -> int:
        return self.collection.count()
