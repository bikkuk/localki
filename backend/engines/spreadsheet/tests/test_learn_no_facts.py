"""The two guarantees of Phase 5.5, checked against the syntax tree.

AST, not grep — 5.4's lesson. A grep guard trips on the comments that *explain*
the rule, so the first response to a red build is to soften the comment, and
that is how a guarantee decays into a naming convention. These tests read the
code.

Guarantee 1: nothing under ``app/learn/`` (or in the learn tool) registers a
fact. A learned value is a count of what the user confirmed, which is the right
basis for a proposal and the wrong basis for a figure (spec D4).

Guarantee 2: ``SourceKind`` has no member for model output, so no code path
exists that could learn from the assistant's own answers (spec D5).
"""
import ast
import unittest
from pathlib import Path

import app.harness.tools as harness_tools
import app.learn as learn_package

_FACT_WRITERS = {"register", "register_fact", "add_fact", "derive"}
_FORBIDDEN_SOURCES = {
    "MODELL", "MODEL", "LLM", "KI", "ASSISTENT", "GENERIERT", "VORSCHLAG",
    "ANGENOMMEN", "AUTOMATISCH",
}


def _learn_modules() -> list[Path]:
    root = Path(learn_package.__file__).parent
    return sorted(p for p in root.glob("*.py"))


def _called_attributes(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                names.add(func.attr)
            elif isinstance(func, ast.Name):
                names.add(func.id)
    return names


class TestNothingHereRegistersAFact(unittest.TestCase):
    def test_the_package_never_calls_a_fact_writer(self):
        modules = _learn_modules()
        self.assertGreaterEqual(len(modules), 5, "the package moved or shrank")
        for path in modules:
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                offending = _called_attributes(tree) & _FACT_WRITERS
                self.assertEqual(set(), offending,
                                 f"{path.name} would register a fact: {offending}")

    def test_the_package_does_not_import_the_fact_store(self):
        for path in _learn_modules():
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        self.assertNotIn("facts", (node.module or "").split("."),
                                         f"{path.name} imports the FactStore")

    def test_the_learn_tool_handler_registers_nothing(self):
        source = Path(harness_tools.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        handler = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "lookup_pattern"
        )
        offending = _called_attributes(handler) & _FACT_WRITERS
        self.assertEqual(set(), offending,
                         f"learn.lookup_pattern would register a fact: {offending}")

    def test_the_package_contains_no_embedding_or_similarity_call(self):
        # Spec §2.1: a similarity-retrieved booking rule is a wrong Konto
        # waiting for a punctuation variant.
        banned = {"embed", "embed_query", "encode", "cosine_similarity", "similarity",
                  "get_close_matches", "ratio", "SequenceMatcher"}
        for path in _learn_modules():
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                self.assertEqual(set(), _called_attributes(tree) & banned)


class TestNothingCanBeLearnedFromTheModel(unittest.TestCase):
    def test_source_kind_has_exactly_the_three_confirmed_origins(self):
        from app.learn.observations import SourceKind

        self.assertEqual({"KORREKTUR", "BESTAETIGT", "HISTORIE"},
                         {member.value for member in SourceKind})

    def test_no_module_smuggles_a_model_ish_source_literal(self):
        for path in _learn_modules():
            with self.subTest(module=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                literals = {
                    node.value.strip().upper()
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                }
                offending = literals & _FORBIDDEN_SOURCES
                self.assertEqual(set(), offending,
                                 f"{path.name} carries a model-ish source: {offending}")

    def test_the_enum_definition_itself_has_three_members(self):
        path = Path(learn_package.__file__).parent / "observations.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        enum_def = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == "SourceKind"
        )
        members = [
            stmt.targets[0].id for stmt in enum_def.body
            if isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Name)
        ]
        self.assertEqual(["KORREKTUR", "BESTAETIGT", "HISTORIE"], members)


if __name__ == "__main__":
    unittest.main()
