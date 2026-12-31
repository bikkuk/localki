"""Subprocess backend harness for isolated end-to-end tests (trust repair 2.6).

Boots the REAL FastAPI backend (uvicorn) as a child process with its entire
storage rebased onto a throwaway directory via ``RAG_APP_HOME``, so route-level
tests exercise the true HTTP surface without ever opening the production store.

Isolation contract:
  - ``RAG_APP_HOME`` points at ``<tmp>/app-home``; data_dir, chroma_dir, the
    engine store (schema_store.db, chroma, logs, workbooks) and every App-2
    store (learning.db, sessions.db, structure_registry.db, corrections,
    audit log) derive from it (2.6 path scrub).
  - Ambient storage-redirect env vars are removed from the child environment;
    an inherited override must never silently re-point the "throwaway" store
    at a real one.
  - Everything else (RAG_OLLAMA_BASE_URL, RAG_BGE_DEVICE via backend/.env,
    proxies for live acceptance runs) is inherited unchanged.

Windows teardown note: the venv ``python.exe`` is a launcher whose *child*
binds the port, so the whole process tree is terminated via psutil — killing
only the Popen handle would orphan a stale server that keeps answering with
old code (SESSION_CONTEXT runtime facts).
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import requests

BACKEND_ROOT = Path(__file__).resolve().parents[3]

# Storage-redirect variables scrubbed from the child environment (see above).
_SCRUBBED_ENV_VARS = (
    "RAG_APP_HOME",
    "RAG_DATA_DIR",
    "RAG_CHROMA_DIR",
    "RAG_ENGINE_DB_PATH",
    "RAG_ENGINE_CHROMA_DIR",
    "RAG_ENGINE_LOG_DIR",
    "LOCALKI_ENGINE_DB_PATH",
    "LOCALKI_ENGINE_CHROMA_DIR",
    "LOCALKI_ENGINE_LOG_DIR",
)


@dataclass
class IsolatedBackend:
    """Handle for a running isolated backend."""

    base_url: str
    port: int
    app_home: Path
    log_path: Path
    proc: subprocess.Popen


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _kill_tree(proc: subprocess.Popen) -> None:
    """Terminate the backend process tree (launcher + real server child)."""
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a pinned requirement
        proc.kill()
        proc.wait(timeout=15)
        return
    try:
        root = psutil.Process(proc.pid)
        procs = root.children(recursive=True) + [root]
    except psutil.NoSuchProcess:
        return
    for entry in procs:
        try:
            entry.terminate()
        except psutil.NoSuchProcess:
            pass
    _gone, alive = psutil.wait_procs(procs, timeout=10)
    for entry in alive:
        try:
            entry.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(alive, timeout=10)
    try:
        # Reap the Popen handle so it never triggers a ResourceWarning on GC.
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - kill above succeeded
        pass


def _log_tail(log_path: Path, max_chars: int = 4000) -> str:
    try:
        return log_path.read_text(encoding="utf-8", errors="replace")[-max_chars:]
    except OSError:
        return "<no backend log captured>"


@contextmanager
def isolated_backend(
    tmp_dir: str | os.PathLike,
    *,
    ollama_base_url: str | None = None,
    extra_env: dict[str, str] | None = None,
    boot_timeout: float = 180.0,
) -> Iterator[IsolatedBackend]:
    """Boot the real backend against ``<tmp_dir>/app-home`` and yield a handle.

    ``ollama_base_url`` overrides RAG_OLLAMA_BASE_URL for the child (pass an
    unroutable endpoint for offline tests — startup probes tolerate failure).
    ``extra_env`` is applied last, on top of the isolation variables.
    """
    app_home = Path(tmp_dir) / "app-home"
    app_home.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    log_path = Path(tmp_dir) / "backend.log"

    env = os.environ.copy()
    for var in _SCRUBBED_ENV_VARS:
        env.pop(var, None)
    env["RAG_APP_HOME"] = str(app_home)
    env["RAG_PORT"] = str(port)
    if ollama_base_url is not None:
        env["RAG_OLLAMA_BASE_URL"] = ollama_base_url
    if extra_env:
        env.update(extra_env)

    log_file = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND_ROOT),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + boot_timeout
        while True:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"isolated backend exited with code {proc.returncode} during boot\n"
                    f"--- backend log tail ---\n{_log_tail(log_path)}"
                )
            try:
                if requests.get(base_url + "/", timeout=3).status_code == 200:
                    break
            except requests.RequestException:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"isolated backend did not become healthy within {boot_timeout:.0f}s\n"
                    f"--- backend log tail ---\n{_log_tail(log_path)}"
                )
            time.sleep(0.5)
        yield IsolatedBackend(
            base_url=base_url,
            port=port,
            app_home=app_home,
            log_path=log_path,
            proc=proc,
        )
    finally:
        _kill_tree(proc)
        log_file.close()
