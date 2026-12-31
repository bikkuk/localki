"""The weights gate and the device choice.

Two things are pinned here that are easy to lose later: the app never
downloads a model at runtime, and it never registers a fact from audio.
"""
import unittest
from pathlib import Path

from app.audio import cuda as audio_cuda
from app.audio import models as asr_models

# A fact producer, whatever it is spelled as at the call site.
_FACT_METHODS = {"register", "register_fact", "derive"}
_FORBIDDEN_IMPORTS = {"huggingface_hub"}


def _fact_calls(tree) -> list[str]:
    import ast

    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in _FACT_METHODS:
                found.append(f"{node.func.attr}() at line {node.lineno}")
    return found


def _forbidden_calls(source_path) -> list[str]:
    import ast

    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    found = _fact_calls(tree)
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for name in names:
            if name.split(".")[0] in _FORBIDDEN_IMPORTS:
                found.append(f"import {name} at line {node.lineno}")
    return found


class TestAsrModelGate(unittest.TestCase):
    def test_missing_model_refuses_in_german_and_names_the_script(self):
        with self.assertRaises(asr_models.AsrModelMissingError) as ctx:
            asr_models.model_path("large-v3", base_dir=Path("Z:/gibt-es-nicht"))
        message = str(ctx.exception)
        self.assertIn("Spracherkennung", message)
        self.assertIn("fetch_asr_model.py", message)
        self.assertNotIn("Traceback", message)

    def test_a_directory_missing_one_file_still_refuses(self):
        """A half-copied model directory must not load as if it were whole."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            half = Path(tmp) / "large-v3"
            half.mkdir()
            (half / "config.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(asr_models.AsrModelMissingError) as ctx:
                asr_models.model_path("large-v3", base_dir=Path(tmp))
            self.assertIn("model.bin", str(ctx.exception))

    def test_audio_package_never_downloads_and_never_registers_a_fact(self):
        """Spec 5.4 D2 and D3, made permanent.

        The D3 half is the important one: audio has no fact producer, which
        is what lets 5.1's money lint redact a spoken figure for free.

        Deliberately parsed, not grepped. A grep guard trips on the very
        comments that explain the rule, and the tempting repair is then to
        soften the comment — which is how a trust guarantee quietly becomes
        a naming convention.
        """
        package = Path(asr_models.__file__).parent
        offenders = []
        for source in sorted(package.rglob("*.py")):
            offenders += [f"{source.name}: {bad}" for bad in _forbidden_calls(source)]
        self.assertEqual([], offenders)

    def test_the_audio_tool_registers_nothing_either(self):
        import ast
        import inspect
        import textwrap

        from app.harness import tools

        tree = ast.parse(textwrap.dedent(inspect.getsource(tools.audio_minutes)))
        self.assertEqual([], _fact_calls(tree))


class TestDeviceChoice(unittest.TestCase):
    def test_cpu_preference_never_touches_cuda(self):
        self.assertEqual(("cpu", "int8"), audio_cuda.choose_device("cpu"))

    def test_cuda_preference_is_honoured_loudly(self):
        """A machine configured for CUDA must fail loudly, not transcribe on CPU."""
        device, _ = audio_cuda.choose_device("cuda")
        self.assertEqual("cuda", device)

    def test_auto_falls_back_to_cpu_without_a_gpu(self):
        original = audio_cuda.cuda_device_count
        audio_cuda.cuda_device_count = lambda: 0
        try:
            self.assertEqual(("cpu", "int8"), audio_cuda.choose_device("auto"))
        finally:
            audio_cuda.cuda_device_count = original

    def test_enabling_cuda_libraries_is_idempotent(self):
        import os

        first = audio_cuda.enable_cuda_libraries()
        before = os.environ.get("PATH", "")
        audio_cuda.enable_cuda_libraries()
        self.assertEqual(before, os.environ.get("PATH", ""))
        for directory in first:
            self.assertIn(directory, before.split(os.pathsep))


if __name__ == "__main__":
    unittest.main()
