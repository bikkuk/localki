from __future__ import annotations
from functools import lru_cache
from app.core.config import settings
from core.ai_core.memory.service import KnowledgeService
from core.ai_core.memory.embeddings import OllamaEmbeddingClient
from core.ai_core.memory.help_kb import HelpKnowledgeBase
from core.ai_core.agents.rag_agent import RAGAgent
from core.ai_core.context.engine import ContextEngine


@lru_cache(maxsize=1)
def get_knowledge_service() -> KnowledgeService:
    return KnowledgeService(
        data_dir=settings.data_dir,
        chroma_dir=settings.chroma_dir,
        ollama_base_url=settings.ollama_base_url,
        embedding_model=settings.ollama_embedding_model,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
        min_chunk_size=settings.min_chunk_size,
        max_chunk_chars=settings.max_chunk_chars,
    )


@lru_cache(maxsize=1)
def get_context_engine() -> ContextEngine:
    return ContextEngine(
        token_budget=settings.context_token_budget,
        compression_strategy=settings.context_compression_strategy,
        memory_decay_rate=settings.context_memory_decay_rate,
        memory_short_term_size=settings.context_memory_short_term_size,
    )


@lru_cache(maxsize=1)
def get_help_kb() -> HelpKnowledgeBase:
    embeddings = OllamaEmbeddingClient(
        base_url=settings.ollama_base_url,
        model=settings.ollama_embedding_model,
    )
    return HelpKnowledgeBase(chroma_dir=settings.chroma_dir, embeddings=embeddings)


@lru_cache(maxsize=1)
def get_rag_agent() -> RAGAgent:
    return RAGAgent(
        ollama_base_url=settings.ollama_base_url,
        chat_model=settings.ollama_chat_model,
        knowledge_service=get_knowledge_service(),
        context_engine=get_context_engine(),
        help_kb=get_help_kb(),
    )
