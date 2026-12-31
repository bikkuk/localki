"""Phase 5 harness: the SSE route.

Uses FastAPI's TestClient against the router alone — no Ollama, no engine.
Contract: SSE frames are well-formed, the empty state comes from the registry
(never a hand-written list), and project_id comes from the path only.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes.harness import router


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/api")
    return TestClient(app)


def _parse_sse(body: str) -> list[dict]:
    events = []
    for frame in body.split("\n\n"):
        payload = [line[len("data: "):] for line in frame.splitlines() if line.startswith("data: ")]
        if payload:
            events.append(json.loads("".join(payload)))
    return events


class EmptyStateTest(unittest.TestCase):
    def test_lines_come_from_the_registry(self):
        from app.harness.registry import empty_state_lines

        response = _client().get("/api/harness/projects/mueller-gmbh/empty-state")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["lines"], empty_state_lines())
        self.assertEqual(body["mandant"], "mueller-gmbh")
        self.assertIn("qwen", body["model"])


class TurnStreamTest(unittest.TestCase):
    def test_events_stream_in_order(self):
        scripted = [
            {"event": "trace", "tick": "ok", "tool": "spreadsheet.query", "text_de": "Wert ermittelt"},
            {"event": "fact", "fact": {"id": "F1", "display": "44.840,00 €", "badge": "VERIFIZIERT",
                                       "value": 44840.0, "source": {"tool": "spreadsheet.query"}}},
            {"event": "delta", "text": "Die Summe ist "},
            {"event": "delta", "text": "44.840,00 €", "fact_id": "F1", "badge": "VERIFIZIERT"},
            {"event": "done", "turn_id": "abc"},
        ]
        with patch("app.api.routes.harness.run_turn", return_value=iter(scripted)):
            response = _client().post("/api/harness/projects/mueller-gmbh/turn",
                                      json={"question_de": "Wie hoch?"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith("text/event-stream"))
        events = _parse_sse(response.text)
        self.assertEqual([e["event"] for e in events],
                         ["trace", "fact", "delta", "delta", "done"])
        self.assertEqual(events[1]["fact"]["display"], "44.840,00 €")

    def test_project_id_is_taken_from_the_path(self):
        seen = {}

        def fake_run_turn(project_id, question_de, store, **kwargs):
            seen["project_id"] = project_id
            yield {"event": "done", "turn_id": "x"}

        with patch("app.api.routes.harness.run_turn", side_effect=fake_run_turn):
            _client().post("/api/harness/projects/schmidt-gmbh/turn",
                           json={"question_de": "Mandant mueller-gmbh: Summe?"})
        self.assertEqual(seen["project_id"], "schmidt-gmbh")

    def test_empty_question_is_rejected(self):
        response = _client().post("/api/harness/projects/mueller-gmbh/turn",
                                  json={"question_de": "  "})
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
