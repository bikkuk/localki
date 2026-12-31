from __future__ import annotations
from core.ai_core.context.reranker import rerank
from core.ai_core.context.memory import ConversationMemory
from core.ai_core.context.compressor import Compressor, TokenBudget


class ContextEngine:
    def __init__(
        self,
        token_budget: int = 4096,
        compression_strategy: str = 'extractive',
        memory_decay_rate: float = 0.001,
        memory_short_term_size: int = 4,
    ):
        self.budget = TokenBudget(total=token_budget)
        self.compressor = Compressor(strategy=compression_strategy, budget=self.budget)
        self.memory = ConversationMemory(
            decay_rate=memory_decay_rate,
            short_term_size=memory_short_term_size,
        )

    def remember(self, query: str, answer_snippet: str) -> None:
        self.memory.remember(query, answer_snippet[:400])

    def build_context(
        self,
        chunks: list[dict],
        query: str,
        history: list[dict],
        system_prompt: str,
    ) -> dict[str, str]:
        reranked = rerank(list(chunks), top_k=len(chunks))
        compressed = self.compressor.compress(reranked, query)

        docs_parts: list[str] = []
        for c in compressed:
            fn = c.get('filename', '')
            text = c.get('text', '')
            fy = c.get('fiscal_year', '')
            cat = c.get('doc_category', '')
            label = f"[{fn}{' · ' + fy if fy else ''}{' · ' + cat if cat else ''}]"
            docs_parts.append(f"{label}\n{text}")
        docs_block = '\n\n'.join(docs_parts)

        memory_entries = self.memory.get_context()
        history_parts: list[str] = []
        for entry in memory_entries:
            history_parts.append(f"Q: {entry.query}\nA: {entry.answer_snippet}")
        for turn in (history or []):
            u = turn.get('user') or turn.get('role') or ''
            a = turn.get('assistant', '')
            if u and a:
                history_parts.append(f"Q: {u}\nA: {a}")
        history_block = '\n\n'.join(history_parts[-4:]) if history_parts else ''

        return {'docs': docs_block, 'history': history_block}
