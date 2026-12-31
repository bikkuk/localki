"""Task 2.5 acceptance: config-injected endpoints everywhere (PROJECT.md 5, Phase 2).

Pre-2.5 defect: App 2 modules bypassed ``app.core.config.settings`` with
hardcoded Ollama endpoints — ``correction_store.py`` (module constant),
``structure_registry/labeler.py`` and ``structure_registry/matcher.py``
(hardcoded default parameters, used as-is by the production route
``app/api/routes/structure_registry.py``). Setting ``RAG_OLLAMA_BASE_URL``
moved the engine and the document path, but these callers kept talking to
127.0.0.1 on the default port.

2.5 contract:
  - ``settings.ollama_base_url`` / ``settings.ollama_chat_model`` /
    ``settings.ollama_embedding_model`` are the single source of truth;
    labeler, matcher and correction_store resolve them at call time when the
    caller does not inject explicit values.
  - ``RAG_OLLAMA_BASE_URL`` reaches ``Settings`` (acceptance env var).
  - No backend Python source contains the default Ollama port literal
    except ``app/core/config.py`` (the one documented default).

Runs fully offline: a local recording HTTP server stands in for Ollama.
"""

from __future__ import annotations

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.core.config import Settings, settings
from core.ai_core.memory import correction_store
from structure_registry.labeler import classify_sync
from structure_registry.matcher import StructureMatcher
from structure_registry.models import ColumnMapping, SheetProposal, StructureProposal

# JSON body that satisfies both the labeler (top-level dict, non-dict values
# are skipped) and the correction-rule extractor (rule/applies_when/priority).
_CHAT_CONTENT = '{"rule": "Testregel", "applies_when": "immer", "priority": 2}'

TEST_CHAT_MODEL = "chat-model-25-test"
TEST_EMBED_MODEL = "embed-model-25-test"


class _RecordingOllamaHandler(BaseHTTPRequestHandler):
    """Minimal fake Ollama: records every POST, answers with valid shapes."""

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {}
        self.server.requests.append((self.path, body))
        if self.path == "/api/chat":
            payload = {"message": {"content": _CHAT_CONTENT}}
        elif self.path == "/api/embed":
            inputs = body.get("input") or [""]
            payload = {"embeddings": [[0.1, 0.2, 0.3] for _ in inputs]}
        else:  # legacy /api/embeddings fallback
            payload = {"embedding": [0.1, 0.2, 0.3]}
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_args):  # silence per-request stderr noise
        pass


def _make_proposal() -> StructureProposal:
    return StructureProposal(
        file_path="akzeptanz_25.xlsx",
        file_hash="deadbeef",
        sheets=[
            SheetProposal(
                sheet_name="Blatt1",
                header_row=1,
                column_mappings=[ColumnMapping(col_index=1, raw_header="Betrag")],
            )
        ],
        skeleton_text_llm='Sheet "Blatt1": col 1 header="Betrag"',
    )


class ConfigInjectedEndpointsTest(unittest.TestCase):
    """Every model call must hit the settings-configured endpoint."""

    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _RecordingOllamaHandler)
        cls.server.requests = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self.server.requests.clear()
        self._saved = (
            settings.ollama_base_url,
            settings.ollama_chat_model,
            settings.ollama_embedding_model,
        )
        settings.ollama_base_url = self.base_url
        settings.ollama_chat_model = TEST_CHAT_MODEL
        settings.ollama_embedding_model = TEST_EMBED_MODEL

    def tearDown(self):
        (
            settings.ollama_base_url,
            settings.ollama_chat_model,
            settings.ollama_embedding_model,
        ) = self._saved

    def _requests_to(self, path: str) -> list[dict]:
        return [body for req_path, body in self.server.requests if req_path == path]

    # -- (a) labeler ---------------------------------------------------------

    def test_labeler_defaults_resolve_from_settings(self):
        classify_sync(_make_proposal())
        chat_calls = self._requests_to("/api/chat")
        self.assertEqual(
            len(chat_calls), 1,
            f"labeler bypassed settings endpoint; recorded: {self.server.requests}",
        )
        self.assertEqual(chat_calls[0].get("model"), TEST_CHAT_MODEL)

    # -- (b) matcher ---------------------------------------------------------

    def test_matcher_defaults_resolve_from_settings(self):
        with TemporaryDirectory() as tmp:
            matcher = StructureMatcher(db_path=Path(tmp) / "registry_25.db")
            result = matcher.match(_make_proposal())
        self.assertFalse(result.matched)  # empty registry — but embed must run
        embed_calls = self._requests_to("/api/embed") + self._requests_to("/api/embeddings")
        self.assertGreaterEqual(
            len(embed_calls), 1,
            f"matcher bypassed settings endpoint; recorded: {self.server.requests}",
        )
        self.assertEqual(embed_calls[0].get("model"), TEST_EMBED_MODEL)

    # -- (c) correction store --------------------------------------------------

    def test_correction_store_resolves_from_settings(self):
        # Since 5.5 the same extracted rule is also offered to the learning
        # layer, which opens the CENTRAL DB. Patch the resolved path, not just
        # settings.app_home — the store guard caught this exact leak here.
        from app.learn import store as learn_store

        with TemporaryDirectory() as tmp, \
                patch.object(learn_store, "db_path",
                             return_value=Path(tmp) / "localki.sqlite3"), \
                patch("core.ai_core.memory.learning_db.insert_correction") as fake_insert:
            correction_store._extract_rule(
                project_id="p-25",
                wrong_answer="42",
                correction_text="Es sind 43.",
            )
        chat_calls = self._requests_to("/api/chat")
        self.assertEqual(
            len(chat_calls), 1,
            f"correction_store bypassed settings endpoint; recorded: {self.server.requests}",
        )
        self.assertEqual(chat_calls[0].get("model"), TEST_CHAT_MODEL)
        fake_insert.assert_called_once()
        self.assertEqual(fake_insert.call_args.kwargs.get("rule"), "Testregel")

    # -- (d) acceptance env var reaches Settings -------------------------------

    def test_env_override_reaches_settings(self):
        env_key = "RAG_OLLAMA_BASE_URL"
        saved = os.environ.get(env_key)
        os.environ[env_key] = "http://127.0.0.1:11500"
        try:
            fresh = Settings(_env_file=None)
            self.assertEqual(fresh.ollama_base_url, "http://127.0.0.1:11500")
        finally:
            if saved is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = saved


class NoHardcodedOllamaPortTest(unittest.TestCase):
    """Repo grep criterion: the default port literal lives ONLY in config.py."""

    def test_backend_python_sources_are_clean(self):
        backend_root = Path(__file__).resolve().parents[3]
        needle = "11" + "434"  # split so this file never matches itself
        allowed = {backend_root / "app" / "core" / "config.py"}
        offenders: list[str] = []
        for py_file in backend_root.rglob("*.py"):
            parts = set(py_file.parts)
            if ".venv" in parts or "__pycache__" in parts or "site-packages" in parts:
                continue
            if py_file in allowed:
                continue
            try:
                text = py_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if needle in text:
                offenders.append(str(py_file.relative_to(backend_root)))
        self.assertEqual(
            offenders, [],
            "hardcoded Ollama port outside app/core/config.py: " + ", ".join(offenders),
        )


if __name__ == "__main__":
    unittest.main()
