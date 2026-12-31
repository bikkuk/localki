"""Making CTranslate2 find the CUDA libraries on Windows, and choosing a device.

This module exists because of one measured trap (spec 5.4 §2). The venv's
torch is CPU-only by design (``RAG_BGE_DEVICE=cpu``), so the CUDA runtime
DLLs a CUDA torch would have installed are simply not on this machine. They
come from the ``nvidia-cublas-cu12`` / ``nvidia-cudnn-cu12`` wheels instead.

⚠ ``os.add_dll_directory()`` does NOT make them findable. Prepending their
``bin`` directories to ``PATH`` does. ``add_dll_directory`` only feeds
``LoadLibraryEx(..., LOAD_LIBRARY_SEARCH_USER_DIRS)``; CTranslate2 resolves
cuBLAS by bare name through the standard search order, which reads ``PATH``.
Both were measured, in that order, with everything else identical.

The failure this prevents is nasty: ``WhisperModel(device="cuda")``
*constructs* fine and then dies on the first encode with "Library
cublas64_12.dll is not found or cannot be loaded", which reads like a broken
GPU rather than a missing directory.
"""

from __future__ import annotations

import glob
import logging
import os
import threading

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_libraries_enabled = False


def nvidia_library_dirs() -> list[str]:
    """Every ``site-packages/nvidia/*/bin`` on this interpreter, or none."""
    try:
        import nvidia
    except ImportError:
        return []
    found: list[str] = []
    for base in list(getattr(nvidia, "__path__", [])):
        found.extend(sorted(glob.glob(os.path.join(base, "*", "bin"))))
    return [d for d in found if os.path.isdir(d)]


def enable_cuda_libraries() -> list[str]:
    """Put the CUDA DLLs on PATH. Idempotent, and a no-op when absent."""
    global _libraries_enabled
    with _lock:
        dirs = nvidia_library_dirs()
        if not dirs or _libraries_enabled:
            return dirs
        current = os.environ.get("PATH", "")
        missing = [d for d in dirs if d not in current.split(os.pathsep)]
        if missing:
            os.environ["PATH"] = os.pathsep.join(missing) + os.pathsep + current
        _libraries_enabled = True
        logger.debug("CUDA-Bibliotheken auf PATH: %s", missing)
        return dirs


def cuda_device_count() -> int:
    """0 when there is no usable GPU, including when CTranslate2 is absent."""
    try:
        import ctranslate2
    except ImportError:
        return 0
    try:
        return int(ctranslate2.get_cuda_device_count())
    except Exception:  # a driver that answers with an error is not a GPU
        logger.exception("CUDA-Geraetezahl nicht ermittelbar")
        return 0


def choose_device(preference: str = "auto") -> tuple[str, str]:
    """``(device, compute_type)``.

    ``preference`` is ``settings.asr_device``. "cuda" is honoured even when
    the count is zero, so a misconfigured machine fails loudly instead of
    quietly transcribing an hour of audio on the CPU.
    """
    wanted = (preference or "auto").strip().lower()
    if wanted == "cpu":
        return "cpu", "int8"
    if wanted == "cuda":
        enable_cuda_libraries()
        return "cuda", "int8_float16"
    enable_cuda_libraries()
    if cuda_device_count() > 0:
        return "cuda", "int8_float16"
    return "cpu", "int8"
