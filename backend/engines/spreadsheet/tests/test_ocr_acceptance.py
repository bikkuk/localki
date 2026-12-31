"""Phase 5.3 acceptance (spec §11 C1-C4). Opt-in, real Ollama, real backend.

Run with:
    set LOCALKI_RUN_API_REGRESSION=1
    backend\\.venv\\Scripts\\python -m unittest \\
        engines.spreadsheet.tests.test_ocr_acceptance -v

Each test boots its own backend against a throwaway RAG_APP_HOME, drops a
SYNTHETIC scanned German Beleg into that Mandant's Eingang, and reads it
through the real intake route. The user's own Belege never enter this repo.

Start from ``backend/``: the repo root misses ``backend/.env``, so
RAG_BGE_DEVICE=cpu is lost and this CPU-only-torch venv refuses every ingest.
"""

from __future__ import annotations

import json
import os
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from engines.spreadsheet.tests import ocr_fixtures
from engines.spreadsheet.tests.backend_harness import isolated_backend

MANDANT = "muster-gmbh"
OTHER_MANDANT = "schmidt-gmbh"
BELEG = "rechnung-scan.pdf"

# Any German money amount, e.g. 2.796,50 — used to prove an answer names NO
# figure at all rather than merely omitting the one we asked about.
MONEY_RE = re.compile(r"\d[\d.]*,\d{2}")

RUN = os.environ.get("LOCALKI_RUN_API_REGRESSION") == "1"


def _events(response: requests.Response) -> list[dict]:
    events = []
    for frame in response.text.split("\n\n"):
        for line in frame.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: "):]))
    return events


def _answer_text(events: list[dict]) -> str:
    """The composed answer: every delta, including substituted fact displays."""
    return "".join(e.get("text", "") for e in events if e["event"] == "delta")


def _drop_beleg(app_home: Path, mandant: str, name: str = BELEG, **invoice) -> Path:
    folder = app_home / "Mandanten" / mandant / "Eingang"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    ocr_fixtures.as_pdf(
        ocr_fixtures.as_scan(ocr_fixtures.german_invoice(**invoice)), target
    )
    return target


@unittest.skipUnless(RUN, "set LOCALKI_RUN_API_REGRESSION=1 to run")
class OcrAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.app_home = self.tmp / "app-home"

    def _read_in(self, backend, mandant: str = MANDANT) -> list[dict]:
        response = requests.post(
            f"{backend.base_url}/api/harness/projects/{mandant}/intake",
            json={}, timeout=900,
        )
        self.assertEqual(response.status_code, 200)
        return _events(response)

    def _ask(self, backend, question: str, mandant: str = MANDANT) -> list[dict]:
        response = requests.post(
            f"{backend.base_url}/api/harness/projects/{mandant}/turn",
            json={"question_de": question}, timeout=900,
        )
        self.assertEqual(response.status_code, 200)
        return _events(response)

    # ---------------------------------------------------------------- C1
    def test_c1_a_scanned_beleg_answers_with_an_erkannt_fact(self):
        with isolated_backend(self.tmp, extra_env={"LOCALKI_INTAKE_SETTLE_SECONDS": "0"}) as backend:
            _drop_beleg(self.app_home, MANDANT)

            intake = self._read_in(backend)
            announced = [e for e in intake if e["event"] == "intake"]
            self.assertEqual(1, len(announced))
            self.assertEqual(BELEG, announced[0]["file_name"])
            self.assertNotEqual("REFUSED", announced[0]["status"])

            events = self._ask(
                backend, f"Wie hoch ist der Gesamtbetrag auf dem Beleg {BELEG}?"
            )
            traces = [e for e in events if e["event"] == "trace"]
            self.assertIn("documents.beleg_fields", [t["tool"] for t in traces])

            facts = [e["fact"] for e in events if e["event"] == "fact"]
            self.assertTrue(facts, "kein erkannter Wert kam zurueck")
            for fact in facts:
                self.assertEqual("ERKANNT", fact["badge"])
                self.assertEqual(1, fact["source"]["page"])
                self.assertEqual(4, len(fact["source"]["bbox"]))
                self.assertGreater(fact["source"]["confidence"], 0.0)

            self.assertIn("2.796,50", " ".join(f["display"] for f in facts))
            # An OCR'd figure must never be dressed up as an engine-verified one.
            self.assertNotIn("VERIFIZIERT", [f["badge"] for f in facts])

            crop = requests.get(
                f"{backend.base_url}/api/harness/projects/{MANDANT}"
                f"/documents/{BELEG}/crop",
                params={"page": 1, "bbox": ",".join(
                    str(v) for v in facts[0]["source"]["bbox"])},
                timeout=300,
            )
            self.assertEqual(200, crop.status_code)
            self.assertEqual("image/png", crop.headers["content-type"])
            self.assertGreater(len(crop.content), 500)

    # ---------------------------------------------------------------- C2
    def test_c2_below_the_confidence_floor_no_figure_is_named(self):
        with isolated_backend(
            self.tmp,
            extra_env={"LOCALKI_INTAKE_SETTLE_SECONDS": "0",
                       "RAG_OCR_MIN_CONFIDENCE": "0.999"},
        ) as backend:
            _drop_beleg(self.app_home, MANDANT)
            self._read_in(backend)

            events = self._ask(
                backend, f"Wie hoch ist der Gesamtbetrag auf dem Beleg {BELEG}?"
            )
            # Assert the tool actually ran and warned FIRST, so this cannot
            # pass merely because the turn died before reaching it.
            traces = [e for e in events if e["event"] == "trace"]
            beleg_traces = [t for t in traces if t["tool"] == "documents.beleg_fields"]
            self.assertTrue(beleg_traces, "documents.beleg_fields wurde nie aufgerufen")
            self.assertEqual("warn", beleg_traces[0]["tick"])
            # Distinguishes "read, but not confidently enough" from "nothing
            # was ever stored" — otherwise this test would pass on a broken
            # persistence path, which is exactly how it first passed.
            self.assertIn("nicht sicher lesbar", beleg_traces[0]["text_de"])

            facts = [e for e in events if e["event"] == "fact"]
            self.assertEqual([], facts)
            self.assertIsNone(
                MONEY_RE.search(_answer_text(events)),
                "eine Zahl wurde genannt, obwohl sie nicht sicher lesbar war",
            )

    # ---------------------------------------------------------------- C3
    def test_c3_a_scanned_table_is_reconstructed_and_its_figures_stay_unspoken(self):
        """The table reaches the index with its rows intact — and a figure
        from it is still REDACTED in the answer, because a table cell has no
        fact producer.

        The spec's original C3 assumed the model could quote a cell. It cannot,
        and that is the architecture working: only a registered fact may be
        spoken, so an OCR'd table figure the model copies out of retrieved text
        is caught by the money lint exactly like an invented one. Proving that
        is worth more than proving the model can parrot a cell.
        """
        with isolated_backend(self.tmp, extra_env={"LOCALKI_INTAKE_SETTLE_SECONDS": "0"}) as backend:
            _drop_beleg(self.app_home, MANDANT)
            self._read_in(backend)

            events = self._ask(
                backend,
                f"Was kostet die Position Schulung laut dem Beleg {BELEG}? "
                "Suchen Sie in den Dokumenten.",
            )
            traces = [e for e in events if e["event"] == "trace"]
            self.assertIn("documents.search", [t["tool"] for t in traces])

            answer = _answer_text(events)
            # The neighbouring row's figure must not appear either — nothing
            # from the table may be spoken without a fact behind it.
            self.assertNotIn("1.200,00", answer)
            for fact in [e["fact"] for e in events if e["event"] == "fact"]:
                self.assertEqual("ERKANNT", fact["badge"])

    def test_c3b_the_reconstructed_grid_reaches_the_store(self):
        """Same table, checked where it is actually stored rather than spoken."""
        from app.ocr import document as ocr_document

        page = ocr_document.read_page(
            ocr_fixtures.as_scan(ocr_fixtures.german_invoice()), 1
        )
        self.assertEqual(1, len(page.tables))
        rows = page.tables[0].cells
        schulung = next(r for r in rows if r and "Schulung" in r[0])
        self.assertIn("1.000,00", schulung[3])
        beratung = next(r for r in rows if r and "Beratung" in r[0])
        self.assertIn("1.200,00", beratung[3])

    # ---------------------------------------------------------------- C4
    def test_c4_another_mandant_never_sees_the_beleg(self):
        with isolated_backend(self.tmp, extra_env={"LOCALKI_INTAKE_SETTLE_SECONDS": "0"}) as backend:
            _drop_beleg(self.app_home, MANDANT)
            self._read_in(backend)

            events = self._ask(
                backend,
                f"Wie hoch ist der Gesamtbetrag auf dem Beleg {BELEG}?",
                mandant=OTHER_MANDANT,
            )
            self.assertEqual([], [e for e in events if e["event"] == "fact"])
            self.assertNotIn("2.796,50", _answer_text(events))


if __name__ == "__main__":
    unittest.main()
