"""Geometry models lifted from RAGFlow's deepdoc/vision (Apache-2.0).

    Copyright 2025 The InfiniFlow Authors. Licensed under the Apache License,
    Version 2.0: http://www.apache.org/licenses/LICENSE-2.0

Trimmed to what two YOLO-style ONNX nets actually need, which is far less than
the upstream module list:

  * ``nms``            from ``vision/operators.py`` (24 lines; the rest is unused)
  * ``OnnxRecognizer`` from ``vision/recognizer.py``, minus the HuggingFace
    download fallback, the PaddleDetection ``scale_factor`` input branch
    (neither model has that input) and the CUDA provider (spec §12.4: CPU
    deliberately, the box already has BGE-M3 and a 14b model on the GPU)
  * ``LayoutModel``    = upstream ``LayoutRecognizer4YOLOv10``, minus the
    remote-DLA client, the Ascend variant and the ocr_res tagging pass —
    we assign words to regions ourselves in ``layout.py``
  * ``TableModel``     = upstream ``TableStructureRecognizer`` as far as
    ``__call__`` only. ``construct_table``/``blockType`` are rejected: they
    import a Chinese tokenizer and emit RAGFlow-shaped HTML. See ``tables.py``.

NOT lifted, and never to be: the upstream detector/recognizer and their
character dictionary. It has no o-umlaut, no eszett, no A/O-umlaut and no Euro
sign, so a CTC decode over it cannot emit them (spec §2).
"""

from __future__ import annotations

import logging
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

logger = logging.getLogger(__name__)


def nms(bboxes: np.ndarray, scores: np.ndarray, iou_thresh: float) -> list[int]:
    x1, y1, x2, y2 = bboxes[:, 0], bboxes[:, 1], bboxes[:, 2], bboxes[:, 3]
    areas = (y2 - y1) * (x2 - x1)
    indices: list[int] = []
    index = scores.argsort()[::-1]
    while index.size > 0:
        i = index[0]
        indices.append(i)
        x11 = np.maximum(x1[i], x1[index[1:]])
        y11 = np.maximum(y1[i], y1[index[1:]])
        x22 = np.minimum(x2[i], x2[index[1:]])
        y22 = np.minimum(y2[i], y2[index[1:]])
        w = np.maximum(0, x22 - x11 + 1)
        h = np.maximum(0, y22 - y11 + 1)
        overlaps = w * h
        ious = overlaps / (areas[i] + areas[index[1:]] - overlaps)
        index = index[np.where(ious <= iou_thresh)[0] + 1]
    return indices


class OnnxRecognizer:
    """One ONNX session plus the pre/post-processing its head expects."""

    labels: list[str] = []

    def __init__(self, onnx_path: Path, labels: list[str] | None = None):
        options = ort.SessionOptions()
        options.enable_cpu_mem_arena = False
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 2
        self.session = ort.InferenceSession(
            str(onnx_path), options=options, providers=["CPUExecutionProvider"]
        )
        self.run_options = ort.RunOptions()
        self.run_options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu")
        self.input_names = [node.name for node in self.session.get_inputs()]
        self.input_shape = self.session.get_inputs()[0].shape[2:4]
        self.label_list = labels if labels is not None else self.labels

    def preprocess(self, image_list: list[np.ndarray]) -> list[dict]:
        inputs = []
        hh, ww = self.input_shape
        for img in image_list:
            h, w = img.shape[:2]
            img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            img = cv2.resize(np.array(img).astype("float32"), (ww, hh))
            img /= 255.0
            img = img.transpose(2, 0, 1)[np.newaxis, :, :, :].astype(np.float32)
            inputs.append({self.input_names[0]: img, "scale_factor": [w / ww, h / hh]})
        return inputs

    def postprocess(self, boxes: np.ndarray, inputs: dict, thr: float) -> list[dict]:
        def xywh2xyxy(x):
            y = np.copy(x)
            y[:, 0] = x[:, 0] - x[:, 2] / 2
            y[:, 1] = x[:, 1] - x[:, 3] / 2
            y[:, 2] = x[:, 0] + x[:, 2] / 2
            y[:, 3] = x[:, 1] + x[:, 3] / 2
            return y

        boxes = np.squeeze(boxes).T
        scores = np.max(boxes[:, 4:], axis=1)
        boxes = boxes[scores > thr, :]
        scores = scores[scores > thr]
        if len(boxes) == 0:
            return []
        class_ids = np.argmax(boxes[:, 4:], axis=1)
        boxes = boxes[:, :4]
        factor = inputs["scale_factor"]
        boxes = np.multiply(
            boxes, np.array([factor[0], factor[1], factor[0], factor[1]]), dtype=np.float32
        )
        boxes = xywh2xyxy(boxes)
        indices: list[int] = []
        for class_id in np.unique(class_ids):
            class_indices = np.where(class_ids == class_id)[0]
            indices.extend(
                class_indices[nms(boxes[class_indices, :], scores[class_indices], 0.2)]
            )
        return [
            {
                "type": self.label_list[class_ids[i]].lower(),
                "bbox": [float(v) for v in boxes[i].tolist()],
                "score": float(scores[i]),
            }
            for i in indices
        ]

    def __call__(self, image_list: list, thr: float = 0.7) -> list[list[dict]]:
        images = [
            np.array(image) if not isinstance(image, np.ndarray) else image
            for image in image_list
        ]
        results = []
        for ins in self.preprocess(images):
            raw = self.session.run(
                None,
                {k: v for k, v in ins.items() if k in self.input_names},
                self.run_options,
            )[0]
            results.append(self.postprocess(raw, ins, thr))
        return results


class LayoutModel(OnnxRecognizer):
    """Upstream LayoutRecognizer4YOLOv10. Duplicate labels are upstream's."""

    labels = [
        "title", "Text", "Reference", "Figure", "Figure caption",
        "Table", "Table caption", "Table caption", "Equation", "Figure caption",
    ]

    def preprocess(self, image_list: list[np.ndarray]) -> list[dict]:
        inputs = []
        new_shape = self.input_shape
        for img in image_list:
            shape = img.shape[:2]
            ratio = min(new_shape[0] / shape[0], new_shape[1] / shape[1])
            new_unpad = int(round(shape[1] * ratio)), int(round(shape[0] * ratio))
            dw, dh = new_shape[1] - new_unpad[0], new_shape[0] - new_unpad[1]
            dw /= 2
            dh /= 2
            ww, hh = new_unpad
            img = np.array(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)).astype(np.float32)
            img = cv2.resize(img, new_unpad, interpolation=cv2.INTER_LINEAR)
            top, bottom = int(round(dh - 0.1)), int(round(dh + 0.1))
            left, right = int(round(dw - 0.1)), int(round(dw + 0.1))
            img = cv2.copyMakeBorder(
                img, top, bottom, left, right, cv2.BORDER_CONSTANT, value=(114, 114, 114)
            )
            img /= 255.0
            img = img.transpose(2, 0, 1)[np.newaxis, :, :, :].astype(np.float32)
            inputs.append(
                {
                    self.input_names[0]: img,
                    "scale_factor": [shape[1] / ww, shape[0] / hh, dw, dh],
                }
            )
        return inputs

    def postprocess(self, boxes: np.ndarray, inputs: dict, thr: float) -> list[dict]:
        thr = 0.08  # upstream: this head's scores run low; the caller's thr is ignored
        boxes = np.squeeze(boxes)
        scores = boxes[:, 4]
        boxes = boxes[scores > thr, :]
        scores = scores[scores > thr]
        if len(boxes) == 0:
            return []
        class_ids = boxes[:, -1].astype(int)
        boxes = boxes[:, :4]
        factor = inputs["scale_factor"]
        boxes[:, 0] -= factor[2]
        boxes[:, 2] -= factor[2]
        boxes[:, 1] -= factor[3]
        boxes[:, 3] -= factor[3]
        boxes = np.multiply(
            boxes, np.array([factor[0], factor[1], factor[0], factor[1]]), dtype=np.float32
        )
        indices: list[int] = []
        for class_id in np.unique(class_ids):
            class_indices = np.where(class_ids == class_id)[0]
            indices.extend(
                class_indices[nms(boxes[class_indices, :], scores[class_indices], 0.45)]
            )
        return [
            {
                "type": self.label_list[class_ids[i]].lower(),
                "bbox": [float(v) for v in boxes[i].tolist()],
                "score": float(scores[i]),
            }
            for i in indices
        ]


class TableModel(OnnxRecognizer):
    """Upstream TableStructureRecognizer, geometry only."""

    labels = [
        "table", "table column", "table row",
        "table column header", "table projected row header", "table spanning cell",
    ]

    def __call__(self, image_list: list, thr: float = 0.2) -> list[list[dict]]:
        tables = super().__call__(image_list, thr)
        results = []
        for table in tables:
            lts = [
                {
                    "label": b["type"],
                    "score": b["score"],
                    "x0": b["bbox"][0],
                    "x1": b["bbox"][2],
                    "top": b["bbox"][1],
                    "bottom": b["bbox"][-1],
                }
                for b in table
            ]
            if not lts:
                results.append([])
                continue

            # Align row edges left/right and column edges top/bottom: the head
            # emits ragged boxes and a ragged grid produces empty cells.
            left = [b["x0"] for b in lts if "row" in b["label"] or "header" in b["label"]]
            right = [b["x1"] for b in lts if "row" in b["label"] or "header" in b["label"]]
            if left:
                left = np.mean(left) if len(left) > 4 else np.min(left)
                right = np.mean(right) if len(right) > 4 else np.max(right)
                for b in lts:
                    if "row" in b["label"] or "header" in b["label"]:
                        b["x0"] = min(b["x0"], left)
                        b["x1"] = max(b["x1"], right)

            top = [b["top"] for b in lts if b["label"] == "table column"]
            bottom = [b["bottom"] for b in lts if b["label"] == "table column"]
            if top:
                top = np.median(top) if len(top) > 4 else np.min(top)
                bottom = np.median(bottom) if len(bottom) > 4 else np.max(bottom)
                for b in lts:
                    if b["label"] == "table column":
                        b["top"] = min(b["top"], top)
                        b["bottom"] = max(b["bottom"], bottom)

            results.append(lts)
        return results
