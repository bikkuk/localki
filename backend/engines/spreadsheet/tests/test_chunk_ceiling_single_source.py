"""One chunk ceiling, defined once. The duplicates disagreed.

The 2026-07-30 Ollama audit measured nomic-embed-text's window at ~5950 chars
of German prose and lowered ``max_chunk_chars`` 6000 -> 4500, because the
largest chunk in the live index was 5999 chars and was being embedded with its
tail silently dropped. That fix landed in ``app/core/config.py`` — but two
other defaults kept their own numbers:

  * ``KnowledgeService.__init__`` still defaulted to **6000**, the exact value
    the audit removed. Only ``services.py`` passes the setting explicitly, so
    any future direct construction would silently reinstate the defect.
  * ``ChunkingConfig`` defaulted to **3000**, with a comment claiming it was
    the nomic-safe limit for German — contradicting the measured 4500.

Same discipline as trust repair 2.5: the setting is the single source, the
defaults resolve from it, and a grep test keeps the literals from coming back.
"""
import inspect
import re
import unittest
from pathlib import Path

from app.core.config import settings
from core.ai_core.memory.chunking import ChunkingConfig
from core.ai_core.memory.service import KnowledgeService


class TestSingleSource(unittest.TestCase):
    def test_chunking_config_defaults_to_the_setting(self):
        self.assertEqual(settings.max_chunk_chars, ChunkingConfig().max_chunk_chars)
        self.assertEqual(settings.chunk_size, ChunkingConfig().chunk_size)
        self.assertEqual(settings.chunk_overlap, ChunkingConfig().chunk_overlap)
        self.assertEqual(settings.min_chunk_size, ChunkingConfig().min_chunk_size)

    def test_the_service_carries_no_competing_default(self):
        """A caller that omits the argument must not get a different ceiling."""
        for name in ("chunk_size", "chunk_overlap", "min_chunk_size", "max_chunk_chars"):
            default = inspect.signature(KnowledgeService.__init__).parameters[name].default
            self.assertIsNone(default, f"{name} still carries its own literal default")

    def test_the_config_module_is_the_only_place_the_ceiling_is_written(self):
        """Grep guard, like 2.5's port-literal test. 6000 must not return."""
        backend = Path(__file__).resolve().parents[3]
        pattern = re.compile(r"max_chunk_chars\s*[:=]\s*\d+")
        offenders = []
        for source in list((backend / "app").rglob("*.py")) + list((backend / "core").rglob("*.py")):
            if source.name.startswith("test_"):
                continue
            for line_no, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line) and source.name != "config.py":
                    offenders.append(f"{source.relative_to(backend)}:{line_no}: {line.strip()}")
        self.assertEqual([], offenders)


if __name__ == "__main__":
    unittest.main()
