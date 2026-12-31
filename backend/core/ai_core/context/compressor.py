from __future__ import annotations


class TokenBudget:
    def __init__(self, total: int = 4096, system_reserve: int = 512, history_reserve: int = 512):
        self.docs_budget = total - system_reserve - history_reserve

    def fits(self, text: str) -> bool:
        return self._estimate(text) <= self.docs_budget

    def trim_to_budget(self, chunks: list[str]) -> list[str]:
        kept: list[str] = []
        used = 0
        for chunk in chunks:
            tokens = self._estimate(chunk)
            if used + tokens > self.docs_budget:
                break
            kept.append(chunk)
            used += tokens
        return kept

    @staticmethod
    def _estimate(text: str) -> int:
        return len(text) // 4


class Compressor:
    def __init__(self, strategy: str = 'extractive', budget: TokenBudget | None = None):
        self.strategy = strategy
        self.budget = budget or TokenBudget()

    def compress(self, chunks: list[dict], query: str) -> list[dict]:
        if self.strategy == 'extractive':
            return self._extractive(chunks, query)
        return chunks[: self.budget.docs_budget // 300]

    def _extractive(self, chunks: list[dict], query: str) -> list[dict]:
        query_terms = set(query.lower().split())
        result: list[dict] = []
        used = 0
        for chunk in chunks:
            text = chunk.get('text', '')
            tokens = TokenBudget._estimate(text)
            if used + tokens > self.budget.docs_budget:
                sentences = [s.strip() for s in text.split('.') if s.strip()]
                relevant = [s for s in sentences if any(t in s.lower() for t in query_terms)]
                trimmed = '. '.join(relevant[:4]) + ('.' if relevant else '')
                if trimmed:
                    result.append({**chunk, 'text': trimmed})
                break
            result.append(chunk)
            used += tokens
        return result
