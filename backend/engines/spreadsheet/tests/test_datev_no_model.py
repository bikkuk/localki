"""The enforcement is the ABSENCE of code, so a test has to prove the absence.

A grep would pass on a comment saying "no LLM here". This walks the AST of
every module in app/datev/ and fails if any of them imports an LLM client or
calls one, and checks that no provenance member means "the model said so"
(spec 5.7a D2). Same idiom as 5.4's missing fact-producer and 5.5's SourceKind.
"""
import ast
import unittest
from pathlib import Path

import app.datev

_FORBIDDEN_IMPORT_TOKENS = ("ollama", "openai", "llm", "transformers", "langchain")
_FORBIDDEN_CALL_TOKENS = ("chat", "generate", "complete", "embed")


def _modules():
    for path in sorted(Path(app.datev.__file__).parent.glob("*.py")):
        yield path, ast.parse(path.read_text(encoding="utf-8"))


class TestNoModelInDatev(unittest.TestCase):
    def test_the_package_has_modules_to_check(self):
        """A guard that silently checks nothing is worse than no guard."""
        self.assertGreaterEqual(len(list(_modules())), 2)

    def test_no_module_in_the_package_imports_an_llm_client(self):
        for path, tree in _modules():
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""]
                for name in names:
                    for forbidden in _FORBIDDEN_IMPORT_TOKENS:
                        self.assertNotIn(
                            forbidden, name.lower(),
                            f"{path.name} imports {name!r}: a model must never "
                            f"reach a Konto or a BU-Schluessel (5.7a D2)",
                        )

    def test_no_module_calls_something_that_looks_like_generation(self):
        for path, tree in _modules():
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                attr = getattr(func, "attr", None) or getattr(func, "id", None)
                if not attr:
                    continue
                for forbidden in _FORBIDDEN_CALL_TOKENS:
                    self.assertNotEqual(
                        attr.lower(), forbidden,
                        f"{path.name} calls {attr}(): nothing in this package "
                        f"may ask a model for a value (5.7a D2)",
                    )

    def test_no_provenance_member_means_the_model(self):
        from app.datev.buchung import Provenienz

        for member in Provenienz.ALL:
            self.assertNotIn(member.lower(),
                             ("modell", "model", "llm", "ki", "ai", "vorschlag"))
