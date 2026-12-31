"""Prompt-fit guard acceptance (app/core/ollama_guard.py).

Pins the behaviour measured against Ollama 0.32.5 on 2026-07-30: an oversized
prompt is NOT rejected by the server, it is silently cut to num_ctx/2 + 2 and
answered anyway. The engine's "refuse, don't truncate" invariant (trust repair
2.1) has to hold at the prompt layer too, not just at ingest.

Runs fully offline — no Ollama call is made; the server's response shapes are
replayed from the measured counts.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from app.core.ollama_guard import (
    PromptTruncatedError,
    assert_embed_input_fits,
    assert_prompt_fit,
    with_num_ctx,
)
from engines.spreadsheet import engine_config


class PromptFitTest(unittest.TestCase):
    """A complete prompt passes; a cut one raises."""

    def test_complete_prompt_passes_even_when_large(self) -> None:
        # 6030 of 8192 was measured as a REAL, untruncated prompt — the guard
        # must not refuse merely because a prompt is big.
        for count in (12, 1200, 6030, 8000):
            with self.subTest(count=count):
                assert_prompt_fit({"prompt_eval_count": count}, 8192, "site")

    def test_plateau_is_detected_as_truncation(self) -> None:
        # Measured plateaus: num_ctx/2 + 2, identical across window sizes.
        for num_ctx, plateau in ((2048, 1026), (4096, 2050), (8192, 4098), (16384, 8194)):
            with self.subTest(num_ctx=num_ctx):
                with self.assertRaises(PromptTruncatedError) as ctx:
                    assert_prompt_fit({"prompt_eval_count": plateau}, num_ctx, "site")
                self.assertEqual(ctx.exception.prompt_eval_count, plateau)
                self.assertEqual(ctx.exception.num_ctx, num_ctx)

    def test_count_at_or_above_window_is_detected(self) -> None:
        """Covers a future Ollama that truncates to the full window instead."""
        with self.assertRaises(PromptTruncatedError):
            assert_prompt_fit({"prompt_eval_count": 8194}, 8192, "site")

    def test_missing_or_unusable_counts_pass_through(self) -> None:
        """Streaming chunks and older servers report no counts — never guess."""
        for body in ({}, {"prompt_eval_count": 0}, {"prompt_eval_count": None},
                     {"prompt_eval_count": "1234"}):
            with self.subTest(body=body):
                assert_prompt_fit(body, 8192, "site")

    def test_error_message_is_german_and_actionable(self) -> None:
        with self.assertRaises(PromptTruncatedError) as ctx:
            assert_prompt_fit({"prompt_eval_count": 4098}, 8192, "memo_engine.generate_memo")
        message = str(ctx.exception)
        self.assertIn("memo_engine.generate_memo", message)
        self.assertIn("abgeschnitten", message)
        self.assertIn("RAG_OLLAMA_NUM_CTX", message)


class EmbedInputFitTest(unittest.TestCase):
    """nomic-embed-text drops the tail of an oversized chunk without erroring."""

    def test_chunk_at_the_configured_ceiling_is_accepted(self) -> None:
        assert_embed_input_fits(["x" * 4500], "site")  # == max_chunk_chars

    def test_oversized_chunk_is_refused(self) -> None:
        with self.assertRaises(PromptTruncatedError):
            assert_embed_input_fits(["x" * 6000], "site")

    def test_offending_chunk_is_identified(self) -> None:
        with self.assertRaises(PromptTruncatedError) as ctx:
            assert_embed_input_fits(["ok", "y" * 9000], "OllamaEmbeddingClient")
        self.assertIn("chunk 1", str(ctx.exception))


class NumCtxResolutionTest(unittest.TestCase):
    """num_ctx must always resolve to a positive explicit value."""

    def setUp(self) -> None:
        engine_config.reset_configuration()
        self.addCleanup(engine_config.reset_configuration)

    def test_default_and_override(self) -> None:
        self.assertEqual(engine_config.get_num_ctx(), 8192)
        engine_config.configure(num_ctx=16384)
        self.assertEqual(engine_config.get_num_ctx(), 16384)

    def test_env_override(self) -> None:
        with patch.dict("os.environ", {"LOCALKI_OLLAMA_NUM_CTX": "4096"}):
            self.assertEqual(engine_config.get_num_ctx(), 4096)

    def test_unusable_values_fall_back_rather_than_disabling_the_window(self) -> None:
        for bad in ("nonsense", 0, -1):
            with self.subTest(bad=bad):
                engine_config.configure(num_ctx=bad)
                self.assertEqual(engine_config.get_num_ctx(), 8192)

    def test_with_num_ctx_does_not_mutate_caller_options(self) -> None:
        original = {"temperature": 0.1}
        merged = with_num_ctx(original, 8192)
        self.assertEqual(merged["num_ctx"], 8192)
        self.assertNotIn("num_ctx", original)

    def test_explicit_num_ctx_wins(self) -> None:
        self.assertEqual(with_num_ctx({"num_ctx": 2048}, 8192)["num_ctx"], 2048)


if __name__ == "__main__":
    unittest.main()
