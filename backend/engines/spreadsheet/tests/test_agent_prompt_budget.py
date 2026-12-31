import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from engines.spreadsheet import answerer as agent


class _FakeLLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def invoke(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return "ok"


class AgentPromptBudgetOverrideTest(unittest.TestCase):
    def setUp(self) -> None:
        # The fake answer "ok" reads as empty to _is_refusal_or_empty_answer,
        # so run_rag_synthesis falls through to the SQLite sample fallback.
        # Without this it opens the PRODUCTION central DB and lets whatever
        # is really ingested decide the outcome of a prompt-budget test.
        empty_store = TemporaryDirectory()
        self.addCleanup(empty_store.cleanup)
        patcher = mock.patch.object(
            agent, "get_engine_db_path",
            return_value=Path(empty_store.name) / "kein-store.sqlite3",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _build_chunks(self) -> list[dict]:
        chunks = []
        for index in range(1, 6):
            section_body = f"Abschnitt {index}: " + ("X" * 800)
            chunks.append(
                {
                    "text": section_body,
                    "metadata": {
                        "sheet_name": f"Sheet{index}",
                        "row_range": f"{index}-{index + 2}",
                    },
                    "rerank_score": 0.9 - (index * 0.01),
                }
            )
        return chunks

    def test_analyst_override_prefers_whole_section_retention(self) -> None:
        fake_llm = _FakeLLM()
        logged_events = []
        chunks = self._build_chunks()

        with mock.patch.dict(
            "os.environ",
            {"LOCALKI_ANALYST_RAG_CONTEXT_MAX_CHARS": "4000"},
            clear=False,
        ), mock.patch.object(agent, "retrieve_chunks", return_value=chunks), mock.patch.object(
            agent,
            "rerank_chunks",
            return_value=chunks,
        ), mock.patch.object(agent, "get_synthesis_llm", return_value=fake_llm), mock.patch.object(
            agent,
            "log_runtime_event",
            side_effect=lambda *args, **kwargs: logged_events.append((args, kwargs)),
        ):
            answer, chunks_used = agent.run_rag_synthesis("Testfrage", "test.xlsx")

        self.assertEqual(answer, "ok")
        self.assertEqual(agent.RAG_CONTEXT_MAX_CHARS, 6000)
        self.assertEqual(chunks_used, 4)
        self.assertEqual(len(fake_llm.prompts), 1)

        prompt = fake_llm.prompts[0]
        self.assertIn("Auszug 4 [Sheet4", prompt)
        self.assertNotIn("Auszug 5 [Sheet5", prompt)
        self.assertIn("[gek", prompt)

        budget_events = [
            args for args, _kwargs in logged_events if len(args) >= 4 and args[1] == "rag_context_budget"
        ]
        self.assertEqual(len(budget_events), 1)
        details = budget_events[0][3]
        self.assertEqual(details["max_context_chars"], 4000)
        self.assertTrue(details["truncated"])
        self.assertEqual(details["truncation_mode"], "section_aware")
        self.assertEqual(details["chunks_in_prompt"], 4)
        self.assertLessEqual(details["bounded_context_chars"], 4000)

    def test_default_path_remains_unchanged_without_override(self) -> None:
        fake_llm = _FakeLLM()
        logged_events = []
        chunks = self._build_chunks()

        with mock.patch.dict("os.environ", {}, clear=False), mock.patch.object(
            agent,
            "retrieve_chunks",
            return_value=chunks,
        ), mock.patch.object(agent, "rerank_chunks", return_value=chunks), mock.patch.object(
            agent,
            "get_synthesis_llm",
            return_value=fake_llm,
        ), mock.patch.object(
            agent,
            "log_runtime_event",
            side_effect=lambda *args, **kwargs: logged_events.append((args, kwargs)),
        ):
            answer, chunks_used = agent.run_rag_synthesis("Testfrage", "test.xlsx")

        self.assertEqual(answer, "ok")
        self.assertEqual(agent.RAG_CONTEXT_MAX_CHARS, 6000)
        self.assertEqual(chunks_used, 5)

        prompt = fake_llm.prompts[0]
        self.assertIn("Auszug 5 [Sheet5", prompt)
        self.assertNotIn("[gek", prompt)

        budget_events = [
            args for args, _kwargs in logged_events if len(args) >= 4 and args[1] == "rag_context_budget"
        ]
        self.assertEqual(len(budget_events), 1)
        details = budget_events[0][3]
        self.assertEqual(details["max_context_chars"], 6000)
        self.assertFalse(details["truncated"])
        self.assertEqual(details["truncation_mode"], "none")
        self.assertEqual(details["chunks_in_prompt"], 5)
        self.assertEqual(details["bounded_context_chars"], details["original_context_chars"])


if __name__ == "__main__":
    unittest.main()
