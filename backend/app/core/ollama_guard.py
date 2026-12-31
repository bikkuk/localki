"""Prompt-fit guard for local Ollama calls.

Ollama does NOT error when a prompt exceeds the context window: it silently
drops the overflow and answers from what is left. Verified against Ollama
0.32.5 on 2026-07-30 — a ~292k-token prompt returned HTTP 200 with
``prompt_eval_count=16386`` and a confident answer built from a fraction of
the input. ``/api/embed`` behaves the same way (oversized input is accepted
and truncated).

For this app that is the worst possible failure mode: the engine's whole
premise is "refuse, don't truncate — never a partial sum" (trust repair 2.1,
``tests/test_refuse_dont_truncate.py``). That invariant was enforced at the
ingest layer only; a prompt silently losing half its evidence bypassed it.

Two rules follow:

1. Always send an explicit ``num_ctx``. Without it the effective window is
   whatever the server happens to pick from its own env and free VRAM — it
   was observed switching between 16384 and 2048 on the same machine within
   one session. A tax figure must not depend on that.
2. Check ``prompt_eval_count`` on the way back. If the model evaluated a
   prompt that fills the window, the prompt was truncated: raise instead of
   returning an answer built on partial evidence.
"""

from __future__ import annotations

from typing import Any

# How Ollama 0.32.5 actually truncates, measured 2026-07-30 against
# qwen2.5:14b by sweeping prompt size and window size:
#
#   num_ctx  8192, prompt ~6030 tok -> prompt_eval_count 6030  (fits, untouched)
#   num_ctx  8192, prompt >8192 tok -> prompt_eval_count 4098  (truncated)
#   num_ctx  2048 / 4096 / 8192 / 16384, oversized prompt
#            -> 1026 / 2050 / 4098 / 8194   i.e. exactly num_ctx/2 + 2
#
# So an overflowing prompt is cut to HALF the window, not to the window, and
# the plateau does not move with num_predict (16/512/900/2048 all identical).
# That means a count anywhere below num_ctx is otherwise legitimate — 6030 of
# 8192 was a complete prompt — and only the plateau itself signals a cut.
#
# The equality is version-specific, so a second rule covers a future build
# that truncates to the full window instead. Prompts are additionally bounded
# by construction upstream (RAG_CONTEXT_MAX_CHARS), which is the durable
# defence; this is the detector for when that bound is wrong.
_PLATEAU_TOLERANCE_TOKENS = 2

# nomic-embed-text runs a 2048-token window (confirmed via /api/ps). Measured
# against German tax prose on 2026-07-30 by bisecting the length at which a
# changed tail marker stops moving the vector: the tail was still read at 5953
# chars and already ignored at 6000, i.e. ~2.91 chars/token.
#
# 2.4 chars/token is used here rather than the measured 2.91 because the ratio
# is content-dependent: figure-dense rows (amounts, "§ 7 Abs. 4 EStG", account
# numbers) tokenize far more finely than prose, so a prose-derived ratio would
# wave through exactly the chunks most likely to overflow. Silent tail loss
# corrupts retrieval invisibly, so the bound is deliberately pessimistic.
EMBED_CONTEXT_TOKENS = 2048
EMBED_CHARS_PER_TOKEN = 2.4


class PromptTruncatedError(RuntimeError):
    """Raised when Ollama silently truncated a prompt to fit the context window."""

    def __init__(self, site: str, prompt_eval_count: int, num_ctx: int) -> None:
        self.site = site
        self.prompt_eval_count = prompt_eval_count
        self.num_ctx = num_ctx
        super().__init__(
            f"Prompt fuer '{site}' wurde vom Modell abgeschnitten "
            f"({prompt_eval_count} von max. {num_ctx} Token belegt). "
            "Die Antwort waere nur auf einem Teil der Belege gebaut worden "
            "und wird deshalb verweigert. Kontextfenster erhoehen "
            "(RAG_OLLAMA_NUM_CTX) oder weniger Kontext einbetten."
        )


def think_field() -> dict[str, Any]:
    """The top-level ``think`` request field, or nothing at all.

    Thinking models consume their reasoning tokens out of ``num_predict`` and
    never put them in ``response``, so against this app's budgets they return
    an empty string with ``done_reason="length"`` (Ollama audit 7.2: gemma4
    scored 2/10 for that reason alone, 7/10 with think off). Unset, the field
    is omitted, which is exactly what every call sent before.
    """
    from app.core.config import settings

    value = settings.ollama_think
    return {} if value is None else {"think": bool(value)}


def reasoning_kwargs() -> dict[str, Any]:
    """``think`` for a site that already uses langchain_ollama.OllamaLLM."""
    from app.core.config import settings

    value = settings.ollama_think
    return {} if value is None else {"reasoning": bool(value)}


def langchain_llm(**kwargs: Any):
    """An Ollama LLM for the engine's LangChain call sites.

    With ``ollama_think`` unset this is the langchain_community client every
    such site has always used - the default path does not change. With it
    set, it is ``langchain_ollama.OllamaLLM``, the client that can send
    ``think`` (as ``reasoning``); the community client cannot, so a thinking
    model behind it would answer text-to-SQL with empty strings.
    """
    from app.core.config import settings

    if settings.ollama_think is None:
        from langchain_community.llms import Ollama
        return Ollama(**kwargs)
    from langchain_ollama import OllamaLLM
    return OllamaLLM(reasoning=bool(settings.ollama_think), **kwargs)


def with_num_ctx(options: dict[str, Any] | None, num_ctx: int) -> dict[str, Any]:
    """Return ``options`` with an explicit ``num_ctx``, without mutating the input.

    An explicitly passed num_ctx wins, so callers that already tuned a call
    site keep their value.
    """
    merged = dict(options or {})
    merged.setdefault("num_ctx", num_ctx)
    return merged


def assert_prompt_fit(response_json: dict[str, Any], num_ctx: int, site: str) -> None:
    """Raise :class:`PromptTruncatedError` if Ollama truncated the prompt.

    ``response_json`` is the decoded body of an ``/api/generate`` or
    ``/api/chat`` call. Responses without ``prompt_eval_count`` (streaming
    chunks, older servers) are passed through untouched — this guard only
    ever fires on positive evidence of truncation.
    """
    raw = response_json.get("prompt_eval_count")
    if not isinstance(raw, int) or raw <= 0:
        return
    plateau = num_ctx // 2 + 2
    at_plateau = abs(raw - plateau) <= _PLATEAU_TOLERANCE_TOKENS
    at_window = raw >= num_ctx
    if at_plateau or at_window:
        raise PromptTruncatedError(site, raw, num_ctx)


def assert_embed_input_fits(texts: list[str], site: str) -> None:
    """Raise if any single text would overflow the embedding model's window.

    ``/api/embed`` returns no token counts, so this is a pre-flight char
    estimate rather than an exact check. It is deliberately conservative:
    a chunk that silently loses its tail produces a vector that no longer
    represents the stored text, which corrupts retrieval quietly.
    """
    ceiling = int(EMBED_CONTEXT_TOKENS * EMBED_CHARS_PER_TOKEN)
    for index, text in enumerate(texts):
        if len(text) > ceiling:
            raise PromptTruncatedError(
                f"{site}[chunk {index}: {len(text)} Zeichen > {ceiling}]",
                EMBED_CONTEXT_TOKENS,
                EMBED_CONTEXT_TOKENS,
            )
