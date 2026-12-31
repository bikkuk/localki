"""LocalKI Spreadsheet Evidence Engine.

App 1's Excel/tax analysis modules, ported per PROJECT.md 4.1 (Task 1.1):

    snapshot.py        <- schema_discovery.py   (ingest: cells, blocks, facts, health)
    query.py           <- text_to_sql.py        (deterministic SQL, sheet ranking)
    answerer.py        <- agent.py              (numeric guards, refusal ordering, CLI)
    analyst.py         <- analyst_agent.py      (ambiguity gates, evidence contracts)
    formulas.py        <- formula_pipeline.py   (formula references, explanation)
    classifier.py      <- query_classifier.py   (route rules)
    embeddings_bge.py  <- local_embeddings.py   (BGE-M3 via FlagEmbedding)
    entity_extractor / learning_store / memo_engine / runtime_observability: as-is
    engine_config.py     <- app_config.py absorbed into app/core/config.py (Task 1.2);
                            this module resolves injected/app settings for the engine

This package is the sole authority for XLSX numbers and formulas. It must never
import FastAPI (route layer lives in app/api/routes/spreadsheet.py) and is never
called from the document-RAG path.

All storage (SQLite, Chroma, logs) resolves under the application data dir via
engine_config; there are no cwd-relative or module-relative path constants and
no hardcoded Ollama endpoints (PROJECT.md Task 1.2, trust repair #5 for App 1
ports).
"""

from __future__ import annotations

from typing import Any


class SpreadsheetEngine:
    """Facade over the spreadsheet engine: ingest / health / query.

    Submodules are imported lazily so the package can be imported (e.g. by the
    route layer or tests) before the heavy engine dependencies are installed.

    ``db_path=None`` resolves to the configured engine database
    (``engine_config.get_engine_db_path()``: settings/env, defaulting to
    the central ``<data_dir>/localki.sqlite3`` since 3.1). ``query()`` always uses the
    configured path; use ``engine_config.configure(engine_db_path=...)`` to
    pin a different one (tests).
    """

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path

    def ingest(self, file_path: str) -> dict[str, Any]:
        """Ingest a workbook into the engine store.

        Returns dict with keys: file_name, sheets_processed, total_rows,
        total_chunks, errors.
        """
        from .snapshot import discover_schema

        return discover_schema(file_path, db_path=self.db_path)

    def health(self, workbook_name: str) -> list[dict[str, Any]]:
        """Per-sheet health report for an ingested workbook."""
        from .snapshot import build_health_report

        return build_health_report(self.db_path, workbook_name)

    def query(self, question_de: str, file_reference: str) -> dict[str, Any]:
        """Answer a German numeric/analytic question against an ingested workbook.

        Wraps answerer.ask (ex agent.py): deterministic SQL with numeric guards,
        refusal before synthesis; the LLM never computes financial truth.
        """
        from .answerer import ask

        return ask(question_de, file_reference)


__all__ = ["SpreadsheetEngine"]
