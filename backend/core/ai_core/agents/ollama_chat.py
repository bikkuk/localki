from __future__ import annotations
import json
import time
import httpx
from typing import Generator

from app.core.ollama_guard import PromptTruncatedError, assert_prompt_fit

# Ollama returns 503 while loading a model into memory. Retry up to this many
# times with linear backoff before giving up.
_MAX_RETRIES = 5
_RETRY_DELAY = 6.0  # seconds between retries


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (503, 502)
    return isinstance(exc, (httpx.ConnectError, httpx.ReadTimeout))


class OllamaChatClient:
    def __init__(self, base_url: str, model: str, num_ctx: int | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        if num_ctx is None:
            from app.core.config import settings
            num_ctx = settings.ollama_num_ctx
        self.num_ctx = num_ctx

    def generate(self, system_prompt: str, user_prompt: str) -> str:
        payload = {
            "model": self.model,
            "stream": False,
            "options": {"num_ctx": self.num_ctx},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES):
            try:
                with httpx.Client(timeout=180.0) as client:
                    response = client.post(f"{self.base_url}/api/chat", json=payload)
                    response.raise_for_status()
                    body = response.json()
                    assert_prompt_fit(body, self.num_ctx, "rag_agent.answer")
                    return body["message"]["content"].strip()
            except Exception as exc:
                last_exc = exc
                if not _is_retryable(exc) or attempt == _MAX_RETRIES - 1:
                    raise
                time.sleep(_RETRY_DELAY)
        raise last_exc  # type: ignore[misc]

    def stream(self, system_prompt: str, user_prompt: str) -> Generator[str, None, None]:
        payload = {
            "model": self.model,
            "stream": True,
            "options": {"num_ctx": self.num_ctx},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES):
            try:
                with httpx.Client(timeout=180.0) as client:
                    with client.stream("POST", f"{self.base_url}/api/chat", json=payload) as response:
                        response.raise_for_status()
                        for line in response.iter_lines():
                            if not line:
                                continue
                            try:
                                chunk = json.loads(line)
                                token = chunk.get("message", {}).get("content", "")
                                if token:
                                    yield token
                                if chunk.get("done"):
                                    # Only the terminating chunk carries token
                                    # counts. Tokens are already out by now, so
                                    # this cannot suppress a truncated answer —
                                    # it makes the caller aware instead of
                                    # letting a partial-evidence answer pass
                                    # for a complete one.
                                    assert_prompt_fit(chunk, self.num_ctx, "rag_agent.stream_answer")
                                    return
                            except PromptTruncatedError:
                                raise
                            except Exception:
                                continue
                        return
            except Exception as exc:
                last_exc = exc
                if not _is_retryable(exc) or attempt == _MAX_RETRIES - 1:
                    raise
                time.sleep(_RETRY_DELAY)
