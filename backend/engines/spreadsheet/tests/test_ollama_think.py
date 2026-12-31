"""``think`` is one setting, sent by every chat/generate call or by none.

Thinking models (gemma4, qwen3.x - the candidates for the 24 GB card) spend
their hidden reasoning out of ``num_predict`` and return an EMPTY answer
against this app's budgets (Ollama audit 7.2). The fix is ``think: false`` on
every call - and a call site that forgets it fails only on the new model, which
is how such a gap ships. Hence the repo-wide check at the bottom.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

from app.core import ollama_guard
from app.core.config import settings


class _ThinkSetting(unittest.TestCase):
    def setUp(self):
        self._saved = settings.ollama_think
        self.addCleanup(setattr, settings, "ollama_think", self._saved)


class ThinkFieldTest(_ThinkSetting):
    def test_unset_sends_nothing_exactly_as_before(self):
        settings.ollama_think = None
        self.assertEqual(ollama_guard.think_field(), {})
        self.assertEqual(ollama_guard.reasoning_kwargs(), {})

    def test_false_is_sent_explicitly(self):
        settings.ollama_think = False
        self.assertEqual(ollama_guard.think_field(), {"think": False})
        self.assertEqual(ollama_guard.reasoning_kwargs(), {"reasoning": False})


class LangchainFactoryTest(_ThinkSetting):
    def test_unset_keeps_the_community_client(self):
        settings.ollama_think = None
        from langchain_community.llms import Ollama
        llm = ollama_guard.langchain_llm(base_url="http://127.0.0.1:1", model="m",
                                         temperature=0.1, num_predict=16, num_ctx=8192)
        self.assertIsInstance(llm, Ollama)

    def test_set_switches_to_the_client_that_can_send_think(self):
        settings.ollama_think = False
        from langchain_ollama import OllamaLLM
        llm = ollama_guard.langchain_llm(base_url="http://127.0.0.1:1", model="m",
                                         temperature=0.1, num_predict=16, num_ctx=8192)
        self.assertIsInstance(llm, OllamaLLM)
        self.assertIs(llm.reasoning, False)
        self.assertEqual(llm.num_ctx, 8192)


class HarnessPayloadTest(_ThinkSetting):
    def _payload(self):
        from app.harness import loop
        sent = {}

        class Response:
            def raise_for_status(self):
                pass

            def json(self):
                return {"message": {"content": ""}, "prompt_eval_count": 10}

        def fake_post(url, json, timeout):
            sent.update(json)
            return Response()

        with mock.patch.object(loop.requests, "post", fake_post):
            loop._chat_via_ollama([{"role": "user", "content": "x"}], [])
        return sent

    def test_the_shipping_chat_call_carries_think_when_set(self):
        settings.ollama_think = False
        self.assertIs(self._payload()["think"], False)

    def test_and_omits_it_when_unset(self):
        settings.ollama_think = None
        self.assertNotIn("think", self._payload())


class EveryCallSiteTest(unittest.TestCase):
    """Repo grep: a file that POSTs to /api/generate or /api/chat must send
    think_field() and an explicit num_ctx. Two sites sent no num_ctx at all
    (correction_store, analyst deep reasoning) until 2026-11-02."""

    # Dev-only shell (never ships) and the guard module itself (docstrings).
    _EXEMPT = {"core/ai_core/agents/ollama_chat.py", "core/ai_core/agents/rag_agent.py",
               "app/core/ollama_guard.py"}

    def test_every_generate_or_chat_caller_sends_think_and_num_ctx(self):
        backend = Path(__file__).resolve().parents[3]
        offenders = []
        for folder in ("app", "core", "engines"):
            for py_file in (backend / folder).rglob("*.py"):
                rel = py_file.relative_to(backend).as_posix()
                if "/tests/" in rel or rel in self._EXEMPT:
                    continue
                text = py_file.read_text(encoding="utf-8", errors="ignore")
                if not re.search(r"/api/(generate|chat)", text) or "post(" not in text:
                    continue
                if "think_field(" not in text or "num_ctx" not in text:
                    offenders.append(rel)
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
