"""The weights gate: refuse offline, never reach for the network.

DeepDoc's own loader falls back to huggingface_hub.snapshot_download at first
use. On the user's offline workstation that is a hang followed by a stack trace.
"""
import unittest
from pathlib import Path

from app.ocr import models as ocr_models


class TestOcrModelsGate(unittest.TestCase):
    def test_missing_weights_refuse_in_german(self):
        with self.assertRaises(ocr_models.OcrModelsMissingError) as ctx:
            ocr_models.model_path("layout", model_dir=Path("Z:/gibt-es-nicht"))
        message = str(ctx.exception)
        self.assertIn("Texterkennung", message)
        self.assertIn("fetch_ocr_models.py", message)
        self.assertNotIn("Traceback", message)

    def test_unknown_model_name_is_refused(self):
        with self.assertRaises(ValueError):
            ocr_models.model_path("rec")

    def test_no_recognizer_artefact_is_referenced_anywhere(self):
        """The §2 defect, made permanent: DeepDoc cannot spell German."""
        package = Path(ocr_models.__file__).parent
        forbidden = ("det.onnx", "rec.onnx", "ocr.res", "huggingface_hub", "snapshot_download")
        offenders = []
        for source in package.rglob("*.py"):
            text = source.read_text(encoding="utf-8")
            for needle in forbidden:
                if needle in text and "test_" not in source.name:
                    offenders.append(f"{source.name}: {needle}")
        self.assertEqual([], offenders)

    def test_real_weights_load_and_report_their_input_shape(self):
        layout = ocr_models.layout_model()
        self.assertEqual([1024, 1024], list(layout.input_shape))
        table = ocr_models.table_model()
        self.assertEqual([640, 640], list(table.input_shape))


if __name__ == "__main__":
    unittest.main()
