"""
schema_discovery.py â€” Module 1 of LocalKI Excel Intelligence System

Scans Excel files, builds semantic schema fingerprints via local Ollama LLM,
stores structured data in SQLite (the configured engine store; since 3.1 the
central localki.sqlite3) and chunks in ChromaDB.

No cloud. No internet. No Excel installation required.
All user-facing messages in German.

Usage:
    python schema_discovery.py path/to/file.xlsx
    python schema_discovery.py path/to/folder/   (processes all .xlsx files)
"""

import json
import hashlib
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import openpyxl
import pandas as pd
from python_calamine import WorkbookClosed
import requests
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, range_boundaries
from openpyxl.utils import get_column_letter

os.environ.setdefault("HF_HUB_OFFLINE", "1")

from .engine_config import (
    get_chroma_collection_name,
    get_chroma_persist_dir,
    get_engine_db_path,
    get_engine_log_dir,
    get_formula_row_cap,
    get_num_ctx,
    get_ollama_model,
    get_ollama_url,
    get_schema_row_cap,
)
from .entity_extractor import (
    compute_file_hash,
    ensure_entity_tables,
    extract_sheet_entities,
    replace_sheet_entities,
    update_file_index,
)
from .embeddings_bge import embed_texts_locally
from app.core.ollama_guard import assert_prompt_fit, think_field

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CHROMA_COLLECTION_BASE = "localki_tax_docs"
CHUNK_ROW_GROUP_SIZE = 7          # rows per chunk for data sheets (5-10 range)
MAX_CHUNK_TOKENS_APPROX = 200     # soft ceiling â€” trim if exceeded
EMBEDDING_BATCH_SIZE = 32
# Trust repair 2.1 (refuse-don't-truncate): the silent sampling caps
# (SCHEMA_SAMPLING_ROW_CAP=2000, nrows=2000, large-file fast path at 1000
# rows) are gone. Sheets ingest fully by default; an optional configured cap
# (engine_config.get_schema_row_cap) marks oversized sheets INCOMPLETE
# instead of truncating them, and queries touching those sheets refuse.
# Trust repair 2.4 (formula completeness first-class): the global
# FORMULA_LOAD_ROW_CAP skip (one oversized sheet disabled formula capture for
# the WHOLE workbook, silently) is gone. Formula capture is planned per sheet
# (engine_config.get_formula_row_cap) and its outcome is persisted per sheet
# as COMPLETE | PARTIAL | NOT_LOADED in sheet_formula_status.
HEADER_SCAN_ROWS = 10             # how many rows to scan for header detection
MAX_TABLE_NAME_LEN = 60
OLLAMA_HEADER_SKIP_THRESHOLD = 30
OLLAMA_HEADER_BATCH_LIMIT = 20
OLLAMA_REQUEST_TIMEOUT_SECS = 90
PERIOD_DEBUG_SAMPLE_LIMIT = 200

def _period_debug_sample_path() -> Path:
    """Period-classification debug sample location (engine log dir)."""
    return get_engine_log_dir() / "period_debug_sample.txt"


# Logging â€” German messages for user-facing, English for internal debug
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("schema_discovery")


# ---------------------------------------------------------------------------
# SQLite setup
# ---------------------------------------------------------------------------

SCHEMA_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS schema_fingerprints (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path       TEXT NOT NULL,
    file_name       TEXT NOT NULL,
    sheet_name      TEXT NOT NULL,
    raw_headers     TEXT,          -- JSON list
    semantic_descriptions TEXT,    -- JSON dict {header: description}
    data_types      TEXT,          -- JSON dict {header: type}
    row_count       INTEGER,
    col_count       INTEGER,
    has_pivot_table INTEGER DEFAULT 0,  -- 0/1 boolean
    header_row_index INTEGER,
    data_start_row  INTEGER,
    ingested_at     TEXT,
    UNIQUE(file_path, sheet_name)
);
"""

WORKBOOK_FILES_DDL = """
CREATE TABLE IF NOT EXISTS workbook_files (
    file_path            TEXT PRIMARY KEY,
    file_name            TEXT NOT NULL,
    file_hash            TEXT NOT NULL,
    workbook_title       TEXT DEFAULT '',
    sheet_count          INTEGER DEFAULT 0,
    defined_name_count   INTEGER DEFAULT 0,
    excel_table_count    INTEGER DEFAULT 0,
    merged_range_count   INTEGER DEFAULT 0,
    block_count          INTEGER DEFAULT 0,
    non_empty_cell_count INTEGER DEFAULT 0,
    formula_cell_count   INTEGER DEFAULT 0,
    comment_count        INTEGER DEFAULT 0,
    hyperlink_count      INTEGER DEFAULT 0,
    external_link_count  INTEGER DEFAULT 0,
    row_layout_count     INTEGER DEFAULT 0,
    column_layout_count  INTEGER DEFAULT 0,
    drawing_object_count INTEGER DEFAULT 0,
    image_count          INTEGER DEFAULT 0,
    chart_count          INTEGER DEFAULT 0,
    formula_reference_count INTEGER DEFAULT 0,
    region_count         INTEGER DEFAULT 0,
    block_cell_link_count INTEGER DEFAULT 0,
    caption_block_count INTEGER DEFAULT 0,
    unassigned_cell_count INTEGER DEFAULT 0,
    row_profile_count    INTEGER DEFAULT 0,
    column_profile_count INTEGER DEFAULT 0,
    canonical_fact_count INTEGER DEFAULT 0,
    ingested_at          TEXT NOT NULL DEFAULT ''
);
"""

WORKBOOK_SHEETS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_sheets (
    file_path            TEXT NOT NULL,
    file_name            TEXT NOT NULL,
    sheet_name           TEXT NOT NULL,
    sheet_index          INTEGER NOT NULL,
    sheet_state          TEXT DEFAULT 'visible',
    is_hidden            INTEGER DEFAULT 0,
    max_row              INTEGER DEFAULT 0,
    max_column           INTEGER DEFAULT 0,
    dimension_ref        TEXT DEFAULT '',
    freeze_panes         TEXT DEFAULT '',
    auto_filter_ref      TEXT DEFAULT '',
    tab_color            TEXT DEFAULT '',
    merged_range_count   INTEGER DEFAULT 0,
    excel_table_count    INTEGER DEFAULT 0,
    non_empty_cell_count INTEGER DEFAULT 0,
    formula_cell_count   INTEGER DEFAULT 0,
    comment_count        INTEGER DEFAULT 0,
    hyperlink_count      INTEGER DEFAULT 0,
    hidden_row_count     INTEGER DEFAULT 0,
    hidden_column_count  INTEGER DEFAULT 0,
    caption_cell_count   INTEGER DEFAULT 0,
    explicit_row_layout_count INTEGER DEFAULT 0,
    explicit_column_layout_count INTEGER DEFAULT 0,
    drawing_object_count INTEGER DEFAULT 0,
    image_count          INTEGER DEFAULT 0,
    chart_count          INTEGER DEFAULT 0,
    formula_reference_count INTEGER DEFAULT 0,
    region_count         INTEGER DEFAULT 0,
    block_cell_link_count INTEGER DEFAULT 0,
    caption_block_count  INTEGER DEFAULT 0,
    unassigned_cell_count INTEGER DEFAULT 0,
    row_profile_count    INTEGER DEFAULT 0,
    column_profile_count INTEGER DEFAULT 0,
    canonical_fact_count INTEGER DEFAULT 0,
    ingested_at          TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name)
);
"""

WORKBOOK_CELLS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_cells (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    cell_ref              TEXT NOT NULL,
    row_index             INTEGER NOT NULL,
    column_index          INTEGER NOT NULL,
    raw_value_text        TEXT DEFAULT '',
    raw_value_type        TEXT DEFAULT '',
    cached_value_text     TEXT DEFAULT '',
    cached_value_type     TEXT DEFAULT '',
    formula_text          TEXT DEFAULT '',
    normalized_number     REAL,
    number_format         TEXT DEFAULT '',
    style_id              INTEGER DEFAULT 0,
    is_date               INTEGER DEFAULT 0,
    is_merged             INTEGER DEFAULT 0,
    merged_range          TEXT DEFAULT '',
    comment_text          TEXT DEFAULT '',
    hyperlink_target      TEXT DEFAULT '',
    font_name             TEXT DEFAULT '',
    font_bold             INTEGER DEFAULT 0,
    font_italic           INTEGER DEFAULT 0,
    fill_color            TEXT DEFAULT '',
    alignment_horizontal  TEXT DEFAULT '',
    alignment_vertical    TEXT DEFAULT '',
    hidden_row            INTEGER DEFAULT 0,
    hidden_column         INTEGER DEFAULT 0,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, cell_ref)
);
"""

WORKBOOK_MERGED_RANGES_DDL = """
CREATE TABLE IF NOT EXISTS workbook_merged_ranges (
    file_path         TEXT NOT NULL,
    file_name         TEXT NOT NULL,
    sheet_name        TEXT NOT NULL,
    range_ref         TEXT NOT NULL,
    min_row           INTEGER NOT NULL,
    max_row           INTEGER NOT NULL,
    min_column        INTEGER NOT NULL,
    max_column        INTEGER NOT NULL,
    anchor_cell_ref   TEXT DEFAULT '',
    anchor_value_text TEXT DEFAULT '',
    ingested_at       TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, range_ref)
);
"""

WORKBOOK_DEFINED_NAMES_DDL = """
CREATE TABLE IF NOT EXISTS workbook_defined_names (
    file_path          TEXT NOT NULL,
    file_name          TEXT NOT NULL,
    defined_name       TEXT NOT NULL,
    scope_sheet        TEXT DEFAULT '',
    refers_to          TEXT DEFAULT '',
    destinations_json  TEXT DEFAULT '[]',
    is_hidden          INTEGER DEFAULT 0,
    ingested_at        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, defined_name, scope_sheet)
);
"""

WORKBOOK_EXCEL_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS workbook_excel_tables (
    file_path           TEXT NOT NULL,
    file_name           TEXT NOT NULL,
    sheet_name          TEXT NOT NULL,
    table_name          TEXT NOT NULL,
    display_name        TEXT DEFAULT '',
    ref                 TEXT DEFAULT '',
    table_style_name    TEXT DEFAULT '',
    header_row_count    INTEGER DEFAULT 0,
    totals_row_shown    INTEGER DEFAULT 0,
    totals_row_count    INTEGER DEFAULT 0,
    ingested_at         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, table_name)
);
"""

WORKBOOK_BLOCKS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_blocks (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    block_id              TEXT NOT NULL,
    anchor_cell_ref       TEXT DEFAULT '',
    min_row               INTEGER NOT NULL,
    max_row               INTEGER NOT NULL,
    min_column            INTEGER NOT NULL,
    max_column            INTEGER NOT NULL,
    non_empty_cell_count  INTEGER DEFAULT 0,
    caption_text          TEXT DEFAULT '',
    caption_cell_ref      TEXT DEFAULT '',
    caption_origin        TEXT DEFAULT '',
    block_kind            TEXT DEFAULT 'cell_cluster',
    row_span_count        INTEGER DEFAULT 0,
    column_span_count     INTEGER DEFAULT 0,
    formula_cell_count    INTEGER DEFAULT 0,
    numeric_cell_count    INTEGER DEFAULT 0,
    text_cell_count       INTEGER DEFAULT 0,
    merged_cell_count     INTEGER DEFAULT 0,
    dominant_value_kind   TEXT DEFAULT '',
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, block_id)
);
"""

WORKBOOK_REGIONS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_regions (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    region_id             TEXT NOT NULL,
    source_block_id       TEXT NOT NULL,
    region_kind           TEXT DEFAULT '',
    anchor_cell_ref       TEXT DEFAULT '',
    min_row               INTEGER NOT NULL,
    max_row               INTEGER NOT NULL,
    min_column            INTEGER NOT NULL,
    max_column            INTEGER NOT NULL,
    section_title         TEXT DEFAULT '',
    contains_period_labels INTEGER DEFAULT 0,
    contains_header_labels INTEGER DEFAULT 0,
    numeric_density       REAL DEFAULT 0,
    text_density          REAL DEFAULT 0,
    formula_density       REAL DEFAULT 0,
    confidence            REAL DEFAULT 0,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, region_id)
);
"""

WORKBOOK_CANONICAL_FACTS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_canonical_facts (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    fact_id               TEXT NOT NULL,
    region_id             TEXT DEFAULT '',
    block_id              TEXT DEFAULT '',
    row_index             INTEGER DEFAULT 0,
    column_index          INTEGER DEFAULT 0,
    source_cell_ref       TEXT NOT NULL,
    label_text            TEXT DEFAULT '',
    canonical_label       TEXT DEFAULT '',
    label_normalized      TEXT DEFAULT '',
    label_cell_ref        TEXT DEFAULT '',
    header_text           TEXT DEFAULT '',
    header_cell_ref       TEXT DEFAULT '',
    period_text           TEXT DEFAULT '',
    period_cell_ref       TEXT DEFAULT '',
    period_grain          TEXT DEFAULT '',
    period_key            TEXT DEFAULT '',
    year_hint             TEXT DEFAULT '',
    quarter_hint          TEXT DEFAULT '',
    section_title         TEXT DEFAULT '',
    currency_hint         TEXT DEFAULT '',
    value_numeric         REAL,
    value_text            TEXT DEFAULT '',
    formula_text          TEXT DEFAULT '',
    total_kind            TEXT DEFAULT '',
    is_total              INTEGER DEFAULT 0,
    is_formula            INTEGER DEFAULT 0,
    flagged               INTEGER DEFAULT 0,
    confidence            REAL DEFAULT 0,
    reviewed              INTEGER DEFAULT 0,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, fact_id)
);
"""

CONFIRMED_LABEL_MAPPINGS_DDL = """
CREATE TABLE IF NOT EXISTS confirmed_label_mappings (
    label_normalized         TEXT NOT NULL,
    header_text_normalized   TEXT DEFAULT '',
    section_title_normalized TEXT DEFAULT '',
    canonical_label          TEXT NOT NULL,
    source_label_text        TEXT DEFAULT '',
    source_header_text       TEXT DEFAULT '',
    source_section_title     TEXT DEFAULT '',
    source_file_name         TEXT DEFAULT '',
    source_sheet_name        TEXT DEFAULT '',
    source_cell_ref          TEXT DEFAULT '',
    confirmed_at             TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (label_normalized, header_text_normalized, section_title_normalized)
);
"""

WORKBOOK_ROW_LAYOUTS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_row_layouts (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    row_index             INTEGER NOT NULL,
    height                REAL,
    custom_height         INTEGER DEFAULT 0,
    hidden                INTEGER DEFAULT 0,
    outline_level         INTEGER DEFAULT 0,
    collapsed             INTEGER DEFAULT 0,
    style_id              INTEGER DEFAULT 0,
    has_style             INTEGER DEFAULT 0,
    thick_top             INTEGER DEFAULT 0,
    thick_bottom          INTEGER DEFAULT 0,
    custom_format         INTEGER DEFAULT 0,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, row_index)
);
"""

WORKBOOK_BLOCK_CELLS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_block_cells (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    block_id              TEXT NOT NULL,
    cell_ref              TEXT NOT NULL,
    row_index             INTEGER NOT NULL,
    column_index          INTEGER NOT NULL,
    relation_role         TEXT DEFAULT 'member',
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, block_id, cell_ref)
);
"""

WORKBOOK_ROW_PROFILES_DDL = """
CREATE TABLE IF NOT EXISTS workbook_row_profiles (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    row_index             INTEGER NOT NULL,
    non_empty_cell_count  INTEGER DEFAULT 0,
    text_cell_count       INTEGER DEFAULT 0,
    numeric_cell_count    INTEGER DEFAULT 0,
    formula_cell_count    INTEGER DEFAULT 0,
    merged_cell_count     INTEGER DEFAULT 0,
    bold_cell_count       INTEGER DEFAULT 0,
    hidden                INTEGER DEFAULT 0,
    dominant_value_kind   TEXT DEFAULT '',
    caption_candidate     TEXT DEFAULT '',
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, row_index)
);
"""

WORKBOOK_COLUMN_PROFILES_DDL = """
CREATE TABLE IF NOT EXISTS workbook_column_profiles (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    column_index          INTEGER NOT NULL,
    column_letter         TEXT NOT NULL,
    non_empty_cell_count  INTEGER DEFAULT 0,
    text_cell_count       INTEGER DEFAULT 0,
    numeric_cell_count    INTEGER DEFAULT 0,
    formula_cell_count    INTEGER DEFAULT 0,
    merged_cell_count     INTEGER DEFAULT 0,
    dominant_value_kind   TEXT DEFAULT '',
    header_candidate      TEXT DEFAULT '',
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, column_index)
);
"""

WORKBOOK_COLUMN_LAYOUTS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_column_layouts (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    column_key            TEXT NOT NULL,
    column_index          INTEGER NOT NULL,
    min_index             INTEGER DEFAULT 0,
    max_index             INTEGER DEFAULT 0,
    width                 REAL,
    custom_width          INTEGER DEFAULT 0,
    hidden                INTEGER DEFAULT 0,
    outline_level         INTEGER DEFAULT 0,
    collapsed             INTEGER DEFAULT 0,
    style_id              INTEGER DEFAULT 0,
    has_style             INTEGER DEFAULT 0,
    best_fit              INTEGER DEFAULT 0,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, column_key)
);
"""

WORKBOOK_DRAWING_OBJECTS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_drawing_objects (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    object_id             TEXT NOT NULL,
    object_type           TEXT NOT NULL,
    anchor_cell_ref       TEXT DEFAULT '',
    name                  TEXT DEFAULT '',
    description           TEXT DEFAULT '',
    width                 REAL,
    height                REAL,
    source_path           TEXT DEFAULT '',
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, object_id)
);
"""

WORKBOOK_FORMULA_REFERENCES_DDL = """
CREATE TABLE IF NOT EXISTS workbook_formula_references (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    source_cell_ref       TEXT NOT NULL,
    reference_ordinal     INTEGER NOT NULL,
    ref_text              TEXT DEFAULT '',
    target_sheet_name     TEXT DEFAULT '',
    target_ref            TEXT DEFAULT '',
    is_cross_sheet        INTEGER DEFAULT 0,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, source_cell_ref, reference_ordinal)
);
"""

WORKBOOK_EXTERNAL_LINKS_DDL = """
CREATE TABLE IF NOT EXISTS workbook_external_links (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    link_index            INTEGER NOT NULL,
    target                TEXT DEFAULT '',
    relationship_id       TEXT DEFAULT '',
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, link_index)
);
"""

SHEET_INGEST_STATUS_DDL = """
CREATE TABLE IF NOT EXISTS sheet_ingest_status (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL,
    sheet_name            TEXT NOT NULL,
    status                TEXT NOT NULL,
    reason_de             TEXT NOT NULL DEFAULT '',
    row_count_seen        INTEGER NOT NULL DEFAULT 0,
    row_cap               INTEGER,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name)
);
"""

INGEST_VERSIONS_DDL = """
CREATE TABLE IF NOT EXISTS ingest_versions (
    version_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path       TEXT NOT NULL,
    file_name       TEXT NOT NULL,
    file_hash       TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL,               -- STAGING | ACTIVE | RETIRED | FAILED | ABANDONED
    staging_db_path TEXT NOT NULL DEFAULT '',
    error_text      TEXT NOT NULL DEFAULT '',
    started_at      TEXT NOT NULL DEFAULT '',
    finished_at     TEXT NOT NULL DEFAULT ''
);
"""

# 2.3 persisted real coordinates: every data-table column keeps its real Excel
# coordinate so citations never have to be reconstructed from row positions.
SHEET_COLUMN_MAP_DDL = """
CREATE TABLE IF NOT EXISTS sheet_column_map (
    file_path       TEXT NOT NULL,
    file_name       TEXT NOT NULL DEFAULT '',
    sheet_name      TEXT NOT NULL,
    column_name     TEXT NOT NULL,
    column_index    INTEGER NOT NULL,
    column_letter   TEXT NOT NULL,
    header_cell_ref TEXT NOT NULL DEFAULT '',
    header_row      INTEGER NOT NULL DEFAULT 0,
    ingested_at     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name, column_name)
);
"""

# 2.4 formula completeness first-class: per-sheet formula capture outcome.
# COMPLETE   - formulas captured for the whole sheet
# PARTIAL    - formulas captured only up to rows_scanned (formula row cap)
# NOT_LOADED - no formulas captured (load failure, legacy .xls, sheet not
#              ingested). A missing row means the ingest predates 2.4 and the
#              state is unknown -> reported as NOT_LOADED with re-import hint.
SHEET_FORMULA_STATUS_DDL = """
CREATE TABLE IF NOT EXISTS sheet_formula_status (
    file_path             TEXT NOT NULL,
    file_name             TEXT NOT NULL DEFAULT '',
    sheet_name            TEXT NOT NULL,
    status                TEXT NOT NULL,
    reason_de             TEXT NOT NULL DEFAULT '',
    formula_cell_count    INTEGER NOT NULL DEFAULT 0,
    rows_scanned          INTEGER NOT NULL DEFAULT 0,
    row_count_seen        INTEGER NOT NULL DEFAULT 0,
    formula_row_cap       INTEGER,
    ingested_at           TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (file_path, sheet_name)
);
"""

LOSSLESS_INDEX_DDLS = [
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_cells_sheet_row_col
    ON workbook_cells (file_path, sheet_name, row_index, column_index);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_cells_sheet_merged
    ON workbook_cells (file_path, sheet_name, merged_range);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_blocks_sheet
    ON workbook_blocks (file_path, sheet_name, min_row, min_column);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_regions_sheet
    ON workbook_regions (file_path, sheet_name, min_row, min_column, region_kind);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_block_cells_sheet
    ON workbook_block_cells (file_path, sheet_name, block_id, row_index, column_index);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_row_profiles_sheet
    ON workbook_row_profiles (file_path, sheet_name, row_index);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_column_profiles_sheet
    ON workbook_column_profiles (file_path, sheet_name, column_index);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_formula_refs_sheet
    ON workbook_formula_references (file_path, sheet_name, source_cell_ref);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_workbook_canonical_facts_sheet
    ON workbook_canonical_facts (file_path, sheet_name, label_normalized, year_hint, quarter_hint);
    """,
]

LOSSLESS_TABLE_COLUMNS: dict[str, list[str]] = {
    "workbook_files": [
        "external_link_count INTEGER DEFAULT 0",
        "row_layout_count INTEGER DEFAULT 0",
        "column_layout_count INTEGER DEFAULT 0",
        "drawing_object_count INTEGER DEFAULT 0",
        "image_count INTEGER DEFAULT 0",
        "chart_count INTEGER DEFAULT 0",
        "formula_reference_count INTEGER DEFAULT 0",
        "region_count INTEGER DEFAULT 0",
        "block_cell_link_count INTEGER DEFAULT 0",
        "caption_block_count INTEGER DEFAULT 0",
        "unassigned_cell_count INTEGER DEFAULT 0",
        "row_profile_count INTEGER DEFAULT 0",
        "column_profile_count INTEGER DEFAULT 0",
        "canonical_fact_count INTEGER DEFAULT 0",
    ],
    "workbook_sheets": [
        "explicit_row_layout_count INTEGER DEFAULT 0",
        "explicit_column_layout_count INTEGER DEFAULT 0",
        "drawing_object_count INTEGER DEFAULT 0",
        "image_count INTEGER DEFAULT 0",
        "chart_count INTEGER DEFAULT 0",
        "formula_reference_count INTEGER DEFAULT 0",
        "region_count INTEGER DEFAULT 0",
        "block_cell_link_count INTEGER DEFAULT 0",
        "caption_block_count INTEGER DEFAULT 0",
        "unassigned_cell_count INTEGER DEFAULT 0",
        "row_profile_count INTEGER DEFAULT 0",
        "column_profile_count INTEGER DEFAULT 0",
        "canonical_fact_count INTEGER DEFAULT 0",
    ],
    "workbook_blocks": [
        "row_span_count INTEGER DEFAULT 0",
        "column_span_count INTEGER DEFAULT 0",
        "formula_cell_count INTEGER DEFAULT 0",
        "numeric_cell_count INTEGER DEFAULT 0",
        "text_cell_count INTEGER DEFAULT 0",
        "merged_cell_count INTEGER DEFAULT 0",
        "dominant_value_kind TEXT DEFAULT ''",
    ],
    "workbook_canonical_facts": [
        "period_grain TEXT DEFAULT ''",
        "period_key TEXT DEFAULT ''",
        "total_kind TEXT DEFAULT ''",
        "reviewed INTEGER DEFAULT 0",
    ],
}


def get_db_connection(db_path: str | None = None) -> sqlite3.Connection:
    """Return a connection to the schema store database."""
    path = str(db_path or get_engine_db_path())
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(SCHEMA_TABLE_DDL)
    ensure_entity_tables(conn)
    ensure_lossless_tables(conn)
    conn.commit()
    return conn


def ensure_lossless_tables(conn: sqlite3.Connection) -> None:
    """Ensure the raw workbook snapshot tables exist."""
    conn.execute(WORKBOOK_FILES_DDL)
    conn.execute(WORKBOOK_SHEETS_DDL)
    conn.execute(WORKBOOK_CELLS_DDL)
    conn.execute(WORKBOOK_MERGED_RANGES_DDL)
    conn.execute(WORKBOOK_DEFINED_NAMES_DDL)
    conn.execute(WORKBOOK_EXCEL_TABLES_DDL)
    conn.execute(WORKBOOK_BLOCKS_DDL)
    conn.execute(WORKBOOK_REGIONS_DDL)
    conn.execute(WORKBOOK_CANONICAL_FACTS_DDL)
    conn.execute(CONFIRMED_LABEL_MAPPINGS_DDL)
    conn.execute(WORKBOOK_BLOCK_CELLS_DDL)
    conn.execute(WORKBOOK_ROW_LAYOUTS_DDL)
    conn.execute(WORKBOOK_ROW_PROFILES_DDL)
    conn.execute(WORKBOOK_COLUMN_PROFILES_DDL)
    conn.execute(WORKBOOK_COLUMN_LAYOUTS_DDL)
    conn.execute(WORKBOOK_DRAWING_OBJECTS_DDL)
    conn.execute(WORKBOOK_FORMULA_REFERENCES_DDL)
    conn.execute(WORKBOOK_EXTERNAL_LINKS_DDL)
    conn.execute(SHEET_INGEST_STATUS_DDL)
    conn.execute(INGEST_VERSIONS_DDL)
    conn.execute(SHEET_COLUMN_MAP_DDL)
    conn.execute(SHEET_FORMULA_STATUS_DDL)
    _ensure_lossless_table_columns(conn)
    for ddl in LOSSLESS_INDEX_DDLS:
        conn.execute(ddl)


def _ensure_lossless_table_columns(conn: sqlite3.Connection) -> None:
    """Backfill newly introduced columns on existing raw snapshot tables."""
    for table_name, column_defs in LOSSLESS_TABLE_COLUMNS.items():
        existing = {
            row[1]
            for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        for column_def in column_defs:
            column_name = column_def.split()[0]
            if column_name in existing:
                continue
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_def}")


def build_health_report(db_path: str | None, workbook_name: str) -> list[dict]:
    """Build a per-sheet workbook health report from persisted SQLite ingestion data."""
    workbook_key = str(workbook_name)
    workbook_file_name = Path(workbook_key).name
    conn = get_db_connection(db_path)
    try:
        conn.row_factory = sqlite3.Row
        workbook_filter = (workbook_key, workbook_file_name)
        file_rows = conn.execute(
            """
            SELECT file_path, file_name
            FROM workbook_files
            WHERE file_path IN (?, ?) OR file_name IN (?, ?)
            ORDER BY ingested_at DESC
            """,
            (*workbook_filter, *workbook_filter),
        ).fetchall()
        if file_rows:
            file_paths = {str(row["file_path"]) for row in file_rows}
            file_names = {str(row["file_name"]) for row in file_rows}
        else:
            file_paths = {workbook_key}
            file_names = {workbook_file_name}

        placeholders_paths = ", ".join("?" for _ in file_paths)
        placeholders_names = ", ".join("?" for _ in file_names)
        filter_sql = (
            f"(file_path IN ({placeholders_paths}) OR file_name IN ({placeholders_names}))"
        )
        params = [*file_paths, *file_names]

        sheet_names: set[str] = set()
        for table_name in (
            "workbook_sheets",
            "schema_fingerprints",
            "workbook_blocks",
            "workbook_canonical_facts",
            "sheet_ingest_status",
        ):
            rows = conn.execute(
                f"SELECT DISTINCT sheet_name FROM {table_name} WHERE {filter_sql}",
                params,
            ).fetchall()
            sheet_names.update(str(row["sheet_name"]) for row in rows if row["sheet_name"])

        report = []
        for sheet_name in sorted(sheet_names):
            scoped_params = [*params, sheet_name]
            row_count_row = conn.execute(
                f"""
                SELECT MAX(row_count) AS row_count
                FROM schema_fingerprints
                WHERE {filter_sql} AND sheet_name = ?
                """,
                scoped_params,
            ).fetchone()
            fallback_row_count_row = conn.execute(
                f"""
                SELECT MAX(max_row) AS row_count
                FROM workbook_sheets
                WHERE {filter_sql} AND sheet_name = ?
                """,
                scoped_params,
            ).fetchone()
            block_row = conn.execute(
                f"""
                SELECT COUNT(*) AS structural_block_count
                FROM workbook_blocks
                WHERE {filter_sql} AND sheet_name = ?
                """,
                scoped_params,
            ).fetchone()
            fact_row = conn.execute(
                f"""
                SELECT
                    MIN(confidence) AS confidence_min,
                    MAX(confidence) AS confidence_max,
                    SUM(CASE WHEN COALESCE(flagged, 0) = 1 THEN 1 ELSE 0 END) AS flagged_fact_count
                FROM workbook_canonical_facts
                WHERE {filter_sql} AND sheet_name = ?
                """,
                scoped_params,
            ).fetchone()

            status_row = conn.execute(
                f"""
                SELECT status, reason_de
                FROM sheet_ingest_status
                WHERE {filter_sql} AND sheet_name = ?
                ORDER BY CASE status WHEN 'INCOMPLETE' THEN 0 ELSE 1 END
                LIMIT 1
                """,
                scoped_params,
            ).fetchone()

            # 2.4: per-sheet formula capture state. No row means the ingest
            # predates 2.4 (or the table is missing in an old DB) - the state
            # is unknown, reported as NOT_LOADED with a re-import hint.
            try:
                formula_status_row = conn.execute(
                    f"""
                    SELECT status, reason_de
                    FROM sheet_formula_status
                    WHERE {filter_sql} AND sheet_name = ?
                    ORDER BY CASE status WHEN 'COMPLETE' THEN 1 ELSE 0 END
                    LIMIT 1
                    """,
                    scoped_params,
                ).fetchone()
            except sqlite3.OperationalError:
                formula_status_row = None

            row_count = (
                row_count_row["row_count"]
                if row_count_row and row_count_row["row_count"] is not None
                else fallback_row_count_row["row_count"] if fallback_row_count_row else 0
            )
            structural_block_count = int(block_row["structural_block_count"] or 0)
            report.append(
                {
                    "sheet_name": sheet_name,
                    "ingest_status": str(status_row["status"]) if status_row else "COMPLETE",
                    "ingest_status_reason": str(status_row["reason_de"] or "") if status_row else "",
                    "formula_status": str(formula_status_row["status"]) if formula_status_row else "NOT_LOADED",
                    "formula_status_reason": (
                        str(formula_status_row["reason_de"] or "")
                        if formula_status_row
                        else (
                            "Formelstatus nicht erfasst (Import vor Reparatur 2.4). "
                            "Datei erneut importieren, um Formeln vollstaendig zu erfassen."
                        )
                    ),
                    "row_count_ingested": int(row_count or 0),
                    "structural_block_count": structural_block_count,
                    "confidence_min": fact_row["confidence_min"] if fact_row else None,
                    "confidence_max": fact_row["confidence_max"] if fact_row else None,
                    "parse_confidence_min": fact_row["confidence_min"] if fact_row else None,
                    "parse_confidence_max": fact_row["confidence_max"] if fact_row else None,
                    "flagged_fact_count": int((fact_row["flagged_fact_count"] if fact_row else 0) or 0),
                    "skipped": structural_block_count == 0,
                }
            )
        return report
    finally:
        conn.close()


def get_flagged_facts(db_path: str | None, workbook_name: str) -> list[dict]:
    """Return flagged canonical facts for a workbook, including review state."""
    workbook_key = str(workbook_name)
    workbook_file_name = Path(workbook_key).name
    conn = get_db_connection(db_path)
    try:
        conn.row_factory = sqlite3.Row
        workbook_filter = (workbook_key, workbook_file_name)
        file_rows = conn.execute(
            """
            SELECT file_path, file_name
            FROM workbook_files
            WHERE file_path IN (?, ?) OR file_name IN (?, ?)
            ORDER BY ingested_at DESC
            """,
            (*workbook_filter, *workbook_filter),
        ).fetchall()
        if file_rows:
            file_paths = {str(row["file_path"]) for row in file_rows}
            file_names = {str(row["file_name"]) for row in file_rows}
        else:
            file_paths = {workbook_key}
            file_names = {workbook_file_name}

        placeholders_paths = ", ".join("?" for _ in file_paths)
        placeholders_names = ", ".join("?" for _ in file_names)
        rows = conn.execute(
            f"""
            SELECT
                sheet_name,
                source_cell_ref,
                canonical_label,
                value_numeric,
                confidence AS parse_confidence,
                CASE
                    WHEN TRIM(COALESCE(label_text, '')) = '' THEN 'missing_label'
                    ELSE ''
                END AS flag_reason,
                COALESCE(reviewed, 0) AS reviewed
            FROM workbook_canonical_facts
            WHERE COALESCE(flagged, 0) = 1
              AND (file_path IN ({placeholders_paths}) OR file_name IN ({placeholders_names}))
            ORDER BY COALESCE(reviewed, 0), sheet_name, row_index, column_index, source_cell_ref
            """,
            [*file_paths, *file_names],
        ).fetchall()
        return [
            {
                "sheet_name": str(row["sheet_name"] or ""),
                "source_cell_ref": str(row["source_cell_ref"] or ""),
                "canonical_label": str(row["canonical_label"] or ""),
                "value_numeric": row["value_numeric"],
                "parse_confidence": row["parse_confidence"],
                "flag_reason": str(row["flag_reason"] or ""),
                "reviewed": int(row["reviewed"] or 0),
            }
            for row in rows
        ]
    finally:
        conn.close()


def mark_fact_reviewed(db_path: str | None, source_cell_ref: str, sheet_name: str) -> int:
    """Mark a flagged canonical fact as reviewed without clearing its flag."""
    conn = get_db_connection(db_path)
    try:
        cursor = conn.execute(
            """
            UPDATE workbook_canonical_facts
            SET reviewed = 1
            WHERE source_cell_ref = ?
              AND sheet_name = ?
              AND COALESCE(flagged, 0) = 1
            """,
            (str(source_cell_ref or "").strip(), str(sheet_name or "").strip()),
        )
        conn.commit()
        return int(cursor.rowcount or 0)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Helper: sanitise names for SQLite table names
# ---------------------------------------------------------------------------

def _file_table_prefix(file_name: str, file_path: str | None = None) -> str:
    """Build a stable table prefix for a workbook."""
    stem = Path(file_name).stem
    if not file_path:
        return stem
    digest = hashlib.sha1(file_path.encode("utf-8")).hexdigest()[:8]
    return f"{stem}_{digest}"


def _sanitize_identifier_part(value: str) -> str:
    """Sanitize one identifier component for SQLite naming."""
    safe = re.sub(r"[^a-zA-Z0-9_äöüÄÖÜß]", "_", value)
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe or "t"


def _legacy_truncated_table_name(
    file_name: str,
    sheet_name: str,
    file_path: str | None = None,
) -> str:
    """Return the old truncation-based table name for cleanup/backward compatibility."""
    raw = f"{_file_table_prefix(file_name, file_path)}__{sheet_name}"
    safe = _sanitize_identifier_part(raw)
    if safe and safe[0].isdigit():
        safe = f"t_{safe}"
    return safe[:MAX_TABLE_NAME_LEN]


def sanitize_table_name(file_name: str, sheet_name: str, file_path: str | None = None) -> str:
    """Create a safe SQLite table name from file + sheet name."""
    prefix = _sanitize_identifier_part(_file_table_prefix(file_name, file_path))
    sheet = _sanitize_identifier_part(sheet_name)
    leading = "t_" if prefix and prefix[0].isdigit() else ""
    full_name = f"{leading}{prefix}__{sheet}"

    if len(full_name) <= MAX_TABLE_NAME_LEN:
        return full_name

    digest_source = f"{file_name}|{file_path or ''}|{sheet_name}"
    digest = hashlib.sha1(digest_source.encode("utf-8")).hexdigest()[:8]
    reserved = len(leading) + len("__") + len("_") + len(digest)
    remaining = max(8, MAX_TABLE_NAME_LEN - reserved)

    sheet_budget = min(len(sheet), max(12, remaining // 3))
    prefix_budget = max(1, remaining - sheet_budget)

    if prefix_budget + sheet_budget > remaining:
        sheet_budget = max(1, remaining - prefix_budget)

    return f"{leading}{prefix[:prefix_budget]}__{sheet[:sheet_budget]}_{digest}"

def normalize_headers(headers: list[Any]) -> list[str]:
    """Normalize headers to non-empty, unique column names for SQLite."""
    normalized: list[str] = []
    seen: dict[str, int] = {}

    for index, header in enumerate(headers, start=1):
        base = re.sub(r"\s+", " ", str(header).strip()) if header is not None else ""
        if not base or base.lower() in {"nan", "none"} or base.startswith("Unnamed:"):
            base = f"Spalte_{index}"

        dedupe_key = base.casefold()
        seen[dedupe_key] = seen.get(dedupe_key, 0) + 1
        if seen[dedupe_key] > 1:
            base = f"{base}_{seen[dedupe_key]}"

        normalized.append(base)

    return normalized


def _value_to_text(value: Any) -> str:
    """Serialize a workbook value for durable raw storage."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    return str(value)


def _value_type_label(value: Any) -> str:
    """Return a compact raw type label for a workbook cell value."""
    if value is None:
        return "empty"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, datetime):
        return "datetime"
    return type(value).__name__


def _coerce_numeric_snapshot(value: Any) -> float | None:
    """Coerce a cell value into a numeric snapshot when that is safe."""
    normalized = normalize_german_number(value)
    if isinstance(normalized, bool):
        return None
    if isinstance(normalized, (int, float)):
        return float(normalized)
    return None


def _cell_has_payload(formula_cell: openpyxl.cell.cell.Cell, cached_value: Any) -> bool:
    """Return True when a cell carries any informational payload."""
    raw_value = getattr(formula_cell, "value", None)
    comment_obj = getattr(formula_cell, "comment", None)
    comment = getattr(comment_obj, "text", "") if comment_obj else ""
    hyperlink = ""
    hyperlink_obj = getattr(formula_cell, "hyperlink", None)
    if hyperlink_obj is not None:
        hyperlink = getattr(hyperlink_obj, "target", "") or getattr(hyperlink_obj, "location", "") or ""

    payloads = [raw_value, cached_value, comment, hyperlink]
    for payload in payloads:
        if payload is None:
            continue
        if isinstance(payload, str) and not payload.strip():
            continue
        return True
    return False


def _color_to_text(color: Any) -> str:
    """Best-effort conversion of openpyxl color objects to a stable text value."""
    if color is None:
        return ""
    for attr in ("rgb", "indexed", "theme", "tint"):
        value = getattr(color, attr, None)
        if value not in (None, ""):
            return str(value)
    return ""


def _sheet_tab_color(ws: openpyxl.worksheet.worksheet.Worksheet) -> str:
    """Extract a stable tab color string when available."""
    sheet_props = getattr(ws, "sheet_properties", None)
    if sheet_props is None:
        return ""
    return _color_to_text(getattr(sheet_props, "tabColor", None))


def _hidden_row_indices(ws: openpyxl.worksheet.worksheet.Worksheet) -> set[int]:
    """Return the set of hidden row indices for a sheet."""
    hidden: set[int] = set()
    row_dimensions = getattr(ws, "row_dimensions", None)
    if row_dimensions is None:
        return hidden
    for index, dim in row_dimensions.items():
        if not getattr(dim, "hidden", False):
            continue
        try:
            hidden.add(int(index))
        except Exception:
            continue
    return hidden


def _hidden_column_indices(ws: openpyxl.worksheet.worksheet.Worksheet) -> set[int]:
    """Return the set of hidden column indices for a sheet."""
    hidden: set[int] = set()
    column_dimensions = getattr(ws, "column_dimensions", None)
    if column_dimensions is None:
        return hidden
    for key, dim in column_dimensions.items():
        if not getattr(dim, "hidden", False):
            continue
        try:
            hidden.add(column_index_from_string(str(key)))
        except Exception:
            continue
    return hidden


def _merged_spans(ws: openpyxl.worksheet.worksheet.Worksheet) -> list[dict]:
    """Return merged range metadata for a sheet."""
    merged_cells = getattr(ws, "merged_cells", None)
    if merged_cells is None:
        return []
    spans = []
    for merge_range in merged_cells.ranges:
        spans.append(
            {
                "range_ref": str(merge_range),
                "min_row": int(merge_range.min_row),
                "max_row": int(merge_range.max_row),
                "min_column": int(merge_range.min_col),
                "max_column": int(merge_range.max_col),
            }
        )
    return spans


def _locate_merged_range(row_index: int, column_index: int, merged_spans: list[dict]) -> str:
    """Return the merged range ref containing a cell, if any."""
    for span in merged_spans:
        if (
            span["min_row"] <= row_index <= span["max_row"]
            and span["min_column"] <= column_index <= span["max_column"]
        ):
            return span["range_ref"]
    return ""


_FORMULA_REF_RE = re.compile(
    r"(?:(?P<sheet>'[^']+'|[A-Za-z0-9_][A-Za-z0-9_\.\- ]*)!)?"
    r"(?P<ref>\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)"
)


def _extract_external_link_rows(
    wb_formulas: openpyxl.Workbook,
    file_path: str,
    file_name: str,
) -> list[tuple]:
    """Extract workbook-level external link metadata when present."""
    rows: list[tuple] = []
    now = datetime.now().isoformat()
    external_links = list(getattr(wb_formulas, "_external_links", []) or [])
    for index, item in enumerate(external_links, start=1):
        target = getattr(item, "file_link", None)
        if target is not None:
            target = getattr(target, "Target", "") or getattr(target, "target", "") or ""
        relationship_id = getattr(item, "id", "") or getattr(item, "Id", "") or ""
        rows.append(
            (
                file_path,
                file_name,
                index,
                str(target or ""),
                str(relationship_id or ""),
                now,
            )
        )
    return rows


def _extract_row_layout_rows(
    ws_formulas: openpyxl.worksheet.worksheet.Worksheet,
    file_path: str,
    file_name: str,
    sheet_name: str,
) -> list[tuple]:
    """Extract explicit row layout metadata for later visual reconstruction."""
    rows: list[tuple] = []
    now = datetime.now().isoformat()
    row_dimensions = getattr(ws_formulas, "row_dimensions", None)
    if row_dimensions is None:
        return rows
    for key, dim in row_dimensions.items():
        try:
            row_index = int(key)
        except Exception:
            continue
        rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                row_index,
                float(dim.height) if dim.height is not None else None,
                1 if bool(getattr(dim, "customHeight", False)) else 0,
                1 if bool(getattr(dim, "hidden", False)) else 0,
                int(getattr(dim, "outlineLevel", 0) or 0),
                1 if bool(getattr(dim, "collapsed", False)) else 0,
                int(getattr(dim, "style_id", 0) or 0),
                1 if bool(getattr(dim, "has_style", False)) else 0,
                1 if bool(getattr(dim, "thickTop", False)) else 0,
                1 if bool(getattr(dim, "thickBot", False)) else 0,
                1 if bool(getattr(dim, "customFormat", False)) else 0,
                now,
            )
        )
    return rows


def _extract_column_layout_rows(
    ws_formulas: openpyxl.worksheet.worksheet.Worksheet,
    file_path: str,
    file_name: str,
    sheet_name: str,
) -> list[tuple]:
    """Extract explicit column layout metadata for later visual reconstruction."""
    rows: list[tuple] = []
    now = datetime.now().isoformat()
    column_dimensions = getattr(ws_formulas, "column_dimensions", None)
    if column_dimensions is None:
        return rows
    for key, dim in column_dimensions.items():
        try:
            column_index = column_index_from_string(str(key))
        except Exception:
            column_index = int(getattr(dim, "min", 0) or 0)
        rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                str(key),
                column_index,
                int(getattr(dim, "min", column_index) or column_index),
                int(getattr(dim, "max", column_index) or column_index),
                float(dim.width) if dim.width is not None else None,
                1 if bool(getattr(dim, "customWidth", False)) else 0,
                1 if bool(getattr(dim, "hidden", False)) else 0,
                int(getattr(dim, "outlineLevel", 0) or 0),
                1 if bool(getattr(dim, "collapsed", False)) else 0,
                int(getattr(dim, "style_id", 0) or 0),
                1 if bool(getattr(dim, "has_style", False)) else 0,
                1 if bool(getattr(dim, "bestFit", False)) else 0,
                now,
            )
        )
    return rows


def _anchor_to_ref(anchor: Any) -> str:
    """Convert an openpyxl anchor object into a best-effort cell reference."""
    if anchor is None:
        return ""
    marker = getattr(anchor, "_from", None)
    if marker is None:
        marker = getattr(anchor, "from", None)
    if marker is None:
        return ""
    row = int(getattr(marker, "row", -1)) + 1
    column = int(getattr(marker, "col", -1)) + 1
    if row < 1 or column < 1:
        return ""
    return f"{get_column_letter(column)}{row}"


def _extract_drawing_object_rows(
    ws_formulas: openpyxl.worksheet.worksheet.Worksheet,
    file_path: str,
    file_name: str,
    sheet_name: str,
) -> list[tuple]:
    """Extract a best-effort inventory of images and charts on a sheet."""
    rows: list[tuple] = []
    now = datetime.now().isoformat()

    for index, image in enumerate(list(getattr(ws_formulas, "_images", []) or []), start=1):
        rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                f"image_{index}",
                "image",
                _anchor_to_ref(getattr(image, "anchor", None)),
                str(getattr(image, "name", "") or ""),
                str(getattr(image, "descr", "") or ""),
                float(getattr(image, "width", 0) or 0),
                float(getattr(image, "height", 0) or 0),
                str(getattr(getattr(image, "ref", None), "path", "") or ""),
                now,
            )
        )

    for index, chart in enumerate(list(getattr(ws_formulas, "_charts", []) or []), start=1):
        rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                f"chart_{index}",
                "chart",
                _anchor_to_ref(getattr(chart, "anchor", None)),
                str(getattr(chart, "title", "") or ""),
                str(getattr(chart, "style", "") or ""),
                None,
                None,
                "",
                now,
            )
        )

    return rows


def _extract_formula_reference_rows(
    sheet_cells: list[dict],
    file_path: str,
    file_name: str,
    sheet_name: str,
) -> list[tuple]:
    """Extract direct formula references for first-pass dependency traceability."""
    rows: list[tuple] = []
    now = datetime.now().isoformat()

    for cell in sheet_cells:
        formula_text = cell.get("formula_text", "")
        if not formula_text:
            continue

        references = []
        for match in _FORMULA_REF_RE.finditer(formula_text):
            ref_text = match.group(0)
            sheet_token = (match.group("sheet") or "").strip()
            target_sheet_name = sheet_token.strip("'")
            target_ref = match.group("ref") or ""
            references.append((ref_text, target_sheet_name, target_ref))

        for ordinal, (ref_text, target_sheet_name, target_ref) in enumerate(references, start=1):
            rows.append(
                (
                    file_path,
                    file_name,
                    sheet_name,
                    cell["cell_ref"],
                    ordinal,
                    ref_text,
                    target_sheet_name,
                    target_ref,
                    1 if bool(target_sheet_name and target_sheet_name != sheet_name) else 0,
                    now,
                )
            )

    return rows


def _extract_defined_name_rows(
    wb_formulas: openpyxl.Workbook,
    file_path: str,
    file_name: str,
) -> list[tuple]:
    """Extract workbook defined names for later traceability."""
    rows: list[tuple] = []
    defined_names = getattr(wb_formulas, "defined_names", None)
    if defined_names is None:
        return rows

    candidates = []
    if hasattr(defined_names, "definedName"):
        candidates = list(getattr(defined_names, "definedName"))
    elif hasattr(defined_names, "values"):
        candidates = list(defined_names.values())

    now = datetime.now().isoformat()
    for item in candidates:
        name = getattr(item, "name", "") or ""
        if not name:
            continue
        local_sheet_id = getattr(item, "localSheetId", None)
        scope_sheet = ""
        if isinstance(local_sheet_id, int) and 0 <= local_sheet_id < len(wb_formulas.worksheets):
            scope_sheet = wb_formulas.worksheets[local_sheet_id].title

        destinations = []
        try:
            destinations = [
                {"sheet_name": sheet_name, "reference": ref}
                for sheet_name, ref in item.destinations
            ]
        except Exception:
            destinations = []

        rows.append(
            (
                file_path,
                file_name,
                name,
                scope_sheet,
                getattr(item, "attr_text", "") or "",
                json.dumps(destinations, ensure_ascii=False),
                1 if bool(getattr(item, "hidden", False)) else 0,
                now,
            )
        )
    return rows


def _extract_excel_table_rows(
    ws_formulas: openpyxl.worksheet.worksheet.Worksheet,
    file_path: str,
    file_name: str,
    sheet_name: str,
) -> list[tuple]:
    """Extract native Excel table metadata from a sheet."""
    rows: list[tuple] = []
    tables = getattr(ws_formulas, "tables", {}) or {}
    now = datetime.now().isoformat()

    for table in tables.values():
        table_name = getattr(table, "name", "") or getattr(table, "displayName", "") or ""
        if not table_name:
            continue
        rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                table_name,
                getattr(table, "displayName", "") or "",
                getattr(table, "ref", "") or "",
                getattr(getattr(table, "tableStyleInfo", None), "name", "") or "",
                int(getattr(table, "headerRowCount", 0) or 0),
                1 if bool(getattr(table, "totalsRowShown", False)) else 0,
                int(getattr(table, "totalsRowCount", 0) or 0),
                now,
            )
        )
    return rows


_CAPTION_TEXT_RE = re.compile(r"[A-Za-zÄÖÜäöüß]")


def _safe_str(v: Any) -> str:
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except Exception:
        pass
    return str(v)


def _normalize_caption_text(text: str) -> str:
    """Normalize candidate caption text without destroying meaning."""
    text = re.sub(r"\s+", " ", str(text) if text is not None else "").strip()
    return text.strip(" |:-")


def _looks_formula_like_text(text: str) -> bool:
    """Return True when text looks like an Excel formula or calculation expression."""
    normalized = (text or "").strip()
    if not normalized:
        return False
    upper = normalized.upper()
    if normalized.startswith("="):
        return True
    if re.search(r"\b[A-Z]{1,3}\d+(?::[A-Z]{1,3}\d+)?\b", upper) and any(
        token in upper for token in ("+", "-", "*", "/", "^")
    ):
        return True
    return False


def _is_caption_text_candidate(text: str) -> bool:
    """Return True when text is label-like enough to serve as a block caption."""
    normalized = _normalize_caption_text(text)
    if not normalized:
        return False
    if len(normalized) > 120:
        return False
    if _looks_numeric(normalized):
        return False
    if _looks_formula_like_text(normalized):
        return False
    if normalized.casefold() in {"true", "false", "none", "null"}:
        return False
    if re.fullmatch(r"\d+[A-Za-z]?", normalized):
        return False
    if re.fullmatch(r"[A-Za-z]{1,3}\d+", normalized):
        return False
    if not _CAPTION_TEXT_RE.search(normalized):
        return False
    word_count = len(normalized.split())
    if word_count > 14:
        return False
    return True


def _caption_candidate_from_cells(
    cells: list[dict],
    *,
    allow_formula_cells: bool = False,
) -> tuple[str, str, float]:
    """Build and score a short caption candidate from nearby text cells."""
    sorted_cells = sorted(cells, key=lambda item: item["column_index"])
    caption_parts: list[str] = []
    seen_parts: set[str] = set()
    first_ref = ""
    bold_count = 0
    merged_count = 0

    for cell in sorted_cells:
        text = cell.get("raw_value_text") or cell.get("cached_value_text") or ""
        normalized = _normalize_caption_text(text)
        if not normalized:
            continue
        if cell.get("formula_text") and not allow_formula_cells:
            continue
        if not _is_caption_text_candidate(normalized):
            continue
        dedupe_key = normalized.casefold()
        if dedupe_key in seen_parts:
            continue
        seen_parts.add(dedupe_key)
        if not first_ref:
            first_ref = cell["cell_ref"]
        caption_parts.append(normalized)
        if cell.get("font_bold"):
            bold_count += 1
        if cell.get("is_merged"):
            merged_count += 1
        if len(caption_parts) >= 3:
            break

    if not caption_parts:
        return "", "", 0.0

    caption_text = " | ".join(caption_parts)
    score = float(len(caption_parts)) * 2.0
    score += min(bold_count, 2) * 0.75
    if merged_count:
        score += 1.5

    longest_part = max(len(part) for part in caption_parts)
    if len(caption_parts) >= 3 and longest_part <= 10 and bold_count == 0 and merged_count == 0:
        score -= 1.5

    return caption_text, first_ref, max(score, 0.0)


def _infer_block_caption(
    sheet_cells: list[dict],
    row_lookup: dict[int, list[dict]],
    merged_spans: list[dict],
    ws_formulas: openpyxl.worksheet.worksheet.Worksheet,
    min_row: int,
    min_column: int,
    max_column: int,
) -> tuple[str, str, str]:
    """Infer a likely caption for a contiguous cell block."""
    candidate_min_col = max(1, min_column - 1)
    candidate_max_col = max_column
    best_caption = ("", "", "", 0.0)

    def register_candidate(
        caption_text: str,
        caption_ref: str,
        origin: str,
        score: float,
    ) -> None:
        nonlocal best_caption
        if not caption_text or score <= 0:
            return
        if score > best_caption[3]:
            best_caption = (caption_text, caption_ref, origin, score)

    for span in merged_spans:
        if span["max_row"] >= min_row or (min_row - span["max_row"]) > 2:
            continue
        if span["max_column"] < candidate_min_col or span["min_column"] > candidate_max_col:
            continue
        anchor = ws_formulas.cell(span["min_row"], span["min_column"])
        text = _normalize_caption_text(_value_to_text(anchor.value))
        if not _is_caption_text_candidate(text):
            continue
        distance_penalty = (min_row - span["max_row"] - 1) * 0.35
        register_candidate(text, anchor.coordinate, "merged_anchor", 6.0 - distance_penalty)

    for row_index in range(min_row - 1, max(0, min_row - 4), -1):
        candidate_cells = [
            cell
            for cell in row_lookup.get(row_index, [])
            if candidate_min_col <= cell["column_index"] <= candidate_max_col
        ]
        if not candidate_cells:
            continue
        if len(candidate_cells) > 6:
            continue
        caption_text, caption_ref, candidate_score = _caption_candidate_from_cells(candidate_cells)
        if caption_text:
            distance_penalty = (min_row - row_index - 1) * 0.5
            register_candidate(
                caption_text,
                caption_ref,
                "preceding_row",
                candidate_score + 3.0 - distance_penalty,
            )

    anchor_candidates = [
        cell
        for cell in sheet_cells
        if cell["row_index"] == min_row and min_column <= cell["column_index"] <= max_column
    ]
    caption_text, caption_ref, candidate_score = _caption_candidate_from_cells(anchor_candidates)
    if caption_text:
        register_candidate(caption_text, caption_ref, "inline_anchor", candidate_score + 1.0)

    return best_caption[:3]


def _infer_sheet_blocks(
    file_path: str,
    file_name: str,
    sheet_name: str,
    sheet_cells: list[dict],
    merged_spans: list[dict],
    ws_formulas: openpyxl.worksheet.worksheet.Worksheet,
) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """Group contiguous non-empty cells into structural blocks with caption hints."""
    if not sheet_cells:
        return [], [], []

    coord_lookup = {
        (cell["row_index"], cell["column_index"]): cell
        for cell in sheet_cells
    }
    row_lookup: dict[int, list[dict]] = {}
    for cell in sheet_cells:
        row_lookup.setdefault(cell["row_index"], []).append(cell)
    for row_cells in row_lookup.values():
        row_cells.sort(key=lambda item: item["column_index"])

    pending = set(coord_lookup.keys())
    now = datetime.now().isoformat()
    block_rows: list[tuple] = []
    block_cell_rows: list[tuple] = []
    region_rows: list[tuple] = []
    block_counter = 0

    while pending:
        start = min(pending)
        queue = [start]
        pending.remove(start)
        cluster = []

        while queue:
            row_index, column_index = queue.pop()
            cluster.append((row_index, column_index))
            for neighbor in (
                (row_index - 1, column_index),
                (row_index + 1, column_index),
                (row_index, column_index - 1),
                (row_index, column_index + 1),
            ):
                if neighbor in pending:
                    pending.remove(neighbor)
                    queue.append(neighbor)

        cluster_cells = [coord_lookup[key] for key in cluster]
        min_row = min(cell["row_index"] for cell in cluster_cells)
        max_row = max(cell["row_index"] for cell in cluster_cells)
        min_column = min(cell["column_index"] for cell in cluster_cells)
        max_column = max(cell["column_index"] for cell in cluster_cells)
        anchor_cell = min(cluster_cells, key=lambda item: (item["row_index"], item["column_index"]))
        formula_cell_count = sum(1 for cell in cluster_cells if cell["formula_text"])
        numeric_cell_count = sum(1 for cell in cluster_cells if cell["normalized_number"] is not None)
        text_cell_count = sum(
            1
            for cell in cluster_cells
            if (
                (cell["raw_value_text"] or cell["cached_value_text"])
                and cell["normalized_number"] is None
            )
        )
        merged_cell_count = sum(1 for cell in cluster_cells if cell["is_merged"])
        dominant_value_kind = "mixed"
        if numeric_cell_count and not text_cell_count:
            dominant_value_kind = "numeric"
        elif text_cell_count and not numeric_cell_count:
            dominant_value_kind = "text"
        elif formula_cell_count and not numeric_cell_count and not text_cell_count:
            dominant_value_kind = "formula"
        caption_text, caption_ref, caption_origin = _infer_block_caption(
            sheet_cells,
            row_lookup,
            merged_spans,
            ws_formulas,
            min_row,
            min_column,
            max_column,
        )

        block_counter += 1
        block_id = f"block_{block_counter}"
        block_rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                block_id,
                anchor_cell["cell_ref"],
                min_row,
                max_row,
                min_column,
                max_column,
                len(cluster_cells),
                caption_text,
                caption_ref,
                caption_origin,
                "cell_cluster",
                max_row - min_row + 1,
                max_column - min_column + 1,
                formula_cell_count,
                numeric_cell_count,
                text_cell_count,
                merged_cell_count,
                dominant_value_kind,
                now,
            )
        )
        region_rows.append(
            _classify_block_region(
                cluster_cells,
                block_id=block_id,
                file_path=file_path,
                file_name=file_name,
                sheet_name=sheet_name,
                anchor_cell_ref=anchor_cell["cell_ref"],
                min_row=min_row,
                max_row=max_row,
                min_column=min_column,
                max_column=max_column,
                caption_text=caption_text,
                caption_origin=caption_origin,
                formula_cell_count=formula_cell_count,
                numeric_cell_count=numeric_cell_count,
                text_cell_count=text_cell_count,
                merged_cell_count=merged_cell_count,
                now=now,
            )
        )

        for cluster_cell in cluster_cells:
            relation_role = "anchor" if cluster_cell["cell_ref"] == anchor_cell["cell_ref"] else "member"
            block_cell_rows.append(
                (
                    file_path,
                    file_name,
                    sheet_name,
                    block_id,
                    cluster_cell["cell_ref"],
                    cluster_cell["row_index"],
                    cluster_cell["column_index"],
                    relation_role,
                    now,
                )
            )

    return block_rows, block_cell_rows, region_rows


def _dominant_value_kind(text_count: int, numeric_count: int, formula_count: int) -> str:
    """Return a compact dominant value label for structural profiling."""
    scored = [
        ("text", text_count),
        ("numeric", numeric_count),
        ("formula", formula_count),
    ]
    scored.sort(key=lambda item: item[1], reverse=True)
    if not scored or scored[0][1] <= 0:
        return ""
    top_kind, top_count = scored[0]
    second_count = scored[1][1] if len(scored) > 1 else 0
    if second_count == top_count and top_count > 0:
        return "mixed"
    return top_kind


_FACT_MARCH_TOKEN = r"(?:mar(?:ch)?|m(?:\u00e4rz|aerz|arz))"
_FACT_HALF_YEAR_UNIT_TOKEN = r"(?:halbjahr|halbjahre|halbj(?:\u00e4hrlich|aehrlich)|semiannual|semi-annual)"
_FACT_YEAR_UNIT_TOKEN = r"(?:jahr|jahre|year|years|j(?:\u00e4hrlich|aehrlich)|annual|annually)"
_FACT_YEAR_TOKEN = r"(?<!\d)(?:19|20)\d{2}(?!\d|\.\d)"
_FACT_FISCAL_YEAR_TOKEN = r"(?:FY\s*['’]?(?:(?:19|20)\d{2}|\d{2}))"


_PERIOD_TEXT_RE = re.compile(
    r"\b("
    rf"{_FACT_YEAR_TOKEN}"
    r"|Q[1-4]"
    r"|H[1-2]"
    r"|HY[1-2]"
    rf"|{_FACT_FISCAL_YEAR_TOKEN}"
    r"|(?:1|2)\.\s?Halbjahr"
    r"|Halbjahr\s?(?:1|2)"
    r"|Jan(?:uary|uar)?|Feb(?:ruary|ruar)?|M(?:ar(?:ch)?|ärz|aerz)|Apr(?:il)?|May|Mai"
    r"|Jun(?:e|i)?|Jul(?:y|i)?|Aug(?:ust)?|Sep(?:tember)?|Okt(?:ober)?|Oct(?:ober)?"
    r"|Nov(?:ember)?|Dez(?:ember)?|Dec(?:ember)?"
    r"|Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
    r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
    r"|tag|tage|daily|day|days"
    r"|woche|wochen|weekly|week|weeks"
    r"|monat|monate|monthly|month|months"
    r"|quartal|quartale|quarter|quarters|vierteljahr|vierteljahre"
    r"|jahr|jahre|year|years|jÃ¤hrlich|jaehrlich|annual|annually"
    r")\b",
    re.IGNORECASE,
)


_PERIOD_TEXT_RE = re.compile(
    r"\b("
    rf"{_FACT_YEAR_TOKEN}"
    r"|Q[1-4]"
    r"|H[1-2]"
    r"|HY[1-2]"
    rf"|{_FACT_FISCAL_YEAR_TOKEN}"
    r"|(?:1|2)\.\s?Halbjahr"
    r"|Halbjahr\s?(?:1|2)"
    r"|Jan(?:uary|uar)?|Feb(?:ruary|ruar)?"
    rf"|{_FACT_MARCH_TOKEN}"
    r"|Apr(?:il)?|May|Mai"
    r"|Jun(?:e|i)?|Jul(?:y|i)?|Aug(?:ust)?|Sep(?:tember)?|Okt(?:ober)?|Oct(?:ober)?"
    r"|Nov(?:ember)?|Dez(?:ember)?|Dec(?:ember)?"
    r"|Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
    r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
    r"|tag|tage|daily|day|days"
    r"|woche|wochen|weekly|week|weeks"
    r"|monat|monate|monthly|month|months"
    r"|quartal|quartale|quarter|quarters|vierteljahr|vierteljahre"
    rf"|{_FACT_YEAR_UNIT_TOKEN}"
    rf"|{_FACT_HALF_YEAR_UNIT_TOKEN}"
    r")\b",
    re.IGNORECASE,
)


def _contains_period_marker(text: str) -> bool:
    """Return True when text contains year, quarter, or month markers."""
    return bool(_PERIOD_TEXT_RE.search(text or ""))


def _block_has_header_like_cells(cluster_cells: list[dict], min_row: int) -> bool:
    """Return True when the first row of a block looks label-heavy."""
    first_row_cells = [
        cell for cell in cluster_cells if cell["row_index"] == min_row
    ]
    headerish_count = 0
    for cell in first_row_cells:
        text = _normalize_caption_text(cell.get("raw_value_text") or cell.get("cached_value_text") or "")
        if not text:
            continue
        if cell.get("formula_text"):
            continue
        if _is_caption_text_candidate(text):
            headerish_count += 1
    return headerish_count >= max(1, min(3, len(first_row_cells)))


def _classify_block_region(
    cluster_cells: list[dict],
    *,
    block_id: str,
    file_path: str,
    file_name: str,
    sheet_name: str,
    anchor_cell_ref: str,
    min_row: int,
    max_row: int,
    min_column: int,
    max_column: int,
    caption_text: str,
    caption_origin: str,
    formula_cell_count: int,
    numeric_cell_count: int,
    text_cell_count: int,
    merged_cell_count: int,
    now: str,
) -> tuple:
    """Build a first-pass spatial region record from a captured block."""
    total_cells = max(1, len(cluster_cells))
    row_span = max_row - min_row + 1
    column_span = max_column - min_column + 1
    numeric_density = numeric_cell_count / total_cells
    text_density = text_cell_count / total_cells
    formula_density = formula_cell_count / total_cells
    contains_period_labels = 1 if any(
        _contains_period_marker(cell.get("raw_value_text") or cell.get("cached_value_text") or "")
        for cell in cluster_cells
    ) else 0
    contains_header_labels = 1 if _block_has_header_like_cells(cluster_cells, min_row) else 0
    looks_tabular = (
        row_span >= 3
        and column_span >= 4
        and contains_header_labels
        and numeric_cell_count >= 3
    )

    region_kind = "mixed_region"
    confidence = 0.45

    if (
        caption_origin == "merged_anchor"
        and row_span <= 2
        and text_density >= 0.5
        and formula_density == 0
    ):
        region_kind = "title_band"
        confidence = 0.9
    elif (
        row_span <= 2
        and text_density >= 0.55
        and contains_header_labels
        and numeric_density <= 0.35
    ):
        region_kind = "header_band"
        confidence = 0.82
    elif formula_density >= 0.4 and numeric_density >= 0.15:
        region_kind = "formula_region"
        confidence = 0.8
    elif numeric_density >= 0.45 and row_span >= 2 and column_span >= 2:
        region_kind = "data_region"
        confidence = 0.84
    elif (
        text_density >= 0.65
        and formula_density <= 0.2
        and numeric_density <= 0.2
        and not looks_tabular
    ):
        region_kind = "note_region"
        confidence = 0.74

    if contains_period_labels and region_kind == "header_band":
        region_kind = "period_header_band"
        confidence = max(confidence, 0.87)

    if merged_cell_count and region_kind == "note_region" and row_span <= 2:
        region_kind = "title_band"
        confidence = max(confidence, 0.8)

    return (
        file_path,
        file_name,
        sheet_name,
        f"{block_id}__region",
        block_id,
        region_kind,
        anchor_cell_ref,
        min_row,
        max_row,
        min_column,
        max_column,
        caption_text,
        contains_period_labels,
        contains_header_labels,
        round(numeric_density, 4),
        round(text_density, 4),
        round(formula_density, 4),
        round(confidence, 4),
        now,
    )


_FACT_YEAR_RE = re.compile(rf"({_FACT_YEAR_TOKEN})")
_FACT_SHORT_FISCAL_YEAR_RE = re.compile(r"\bFY\s*['’]?(\d{2})\b", re.IGNORECASE)
_FACT_QUARTER_RE = re.compile(r"\b(Q[1-4])\b", re.IGNORECASE)
_FACT_QUARTER_VALUE_RE = re.compile(
    r"\b(?:Q([1-4])|([1-4])\.\s*(?:Quartal|Quarter)|(?:Quartal|Quarter)\s*([1-4]))\b",
    re.IGNORECASE,
)
_FACT_HALF_RE = re.compile(
    r"\b(H[1-2]|HY[1-2]|(?:1|2)\.\s?Halbjahr|Halbjahr\s?(?:1|2))\b",
    re.IGNORECASE,
)
_FACT_HALF_VALUE_RE = re.compile(
    r"\b(?:H([1-2])|HY([1-2])|([1-2])\.\s*Halbjahr|Halbjahr\s*([1-2]))\b",
    re.IGNORECASE,
)
_FACT_YEAR_MONTH_RE = re.compile(r"\b((?:19|20)\d{2})[-/.](0?[1-9]|1[0-2])\b")
_FACT_MONTH_YEAR_RE = re.compile(r"\b(0?[1-9]|1[0-2])[-/.]((?:19|20)\d{2})\b")
_FACT_PERIOD_UNIT_RE = re.compile(
    r"\b("
    r"tag|tage|daily|day|days"
    r"|woche|wochen|weekly|week|weeks"
    r"|monat|monate|monthly|month|months"
    r"|quartal|quartale|quarter|quarters|vierteljahr|vierteljahre"
    r"|jahr|jahre|year|years|jährlich|jaehrlich|annual|annually"
    r"|halbjahr|halbjahre|halbjährlich|halbjaehrlich|semiannual|semi-annual"
    r")\b",
    re.IGNORECASE,
)
_FACT_CURRENCY_RE = re.compile(r"\b(EUR|USD|GBP|CHF|TEUR|KEUR|TUSD)\b|[€$£]", re.IGNORECASE)
_FACT_PER_PERIOD_RE = re.compile(r"\b(pro|per)\b", re.IGNORECASE)
_FACT_TOTAL_RE = re.compile(
    r"\b(total|sum|summe|gesamt|insgesamt|subtotal|zwischensumme)\b",
    re.IGNORECASE,
)
_FACT_SUBTOTAL_RE = re.compile(r"\b(subtotal|zwischensumme)\b", re.IGNORECASE)
_FACT_EXPLICIT_TOTAL_RE = re.compile(r"\b(total|sum|summe|gesamt|insgesamt)\b", re.IGNORECASE)
_FACT_RESULT_METRIC_RE = re.compile(
    r"\b(saldo|ergebnis|gewinn|verlust|profit|income|earnings|netto|brutto)\b",
    re.IGNORECASE,
)
_FACT_PERIOD_TOTAL_RE = re.compile(
    r"\b(total|sum|summe|gesamt|insgesamt|subtotal|zwischensumme)\b",
    re.IGNORECASE,
)
_FACT_MONTH_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("01", re.compile(r"\bjan(?:uary|uar)?\b", re.IGNORECASE)),
    ("02", re.compile(r"\bfeb(?:ruary|ruar)?\b", re.IGNORECASE)),
    ("03", re.compile(r"\b(?:mar(?:ch)?|maerz|marz)\b", re.IGNORECASE)),
    ("04", re.compile(r"\bapr(?:il)?\b", re.IGNORECASE)),
    ("05", re.compile(r"\b(?:may|mai)\b", re.IGNORECASE)),
    ("06", re.compile(r"\bjun(?:e|i)?\b", re.IGNORECASE)),
    ("07", re.compile(r"\bjul(?:y|i)?\b", re.IGNORECASE)),
    ("08", re.compile(r"\baug(?:ust)?\b", re.IGNORECASE)),
    ("09", re.compile(r"\bsep(?:t|tember)?\b", re.IGNORECASE)),
    ("10", re.compile(r"\b(?:oct|okt)(?:ober)?\b", re.IGNORECASE)),
    ("11", re.compile(r"\bnov(?:ember)?\b", re.IGNORECASE)),
    ("12", re.compile(r"\b(?:dec|dez)(?:ember)?\b", re.IGNORECASE)),
)

_FACT_PERIOD_UNIT_RE = re.compile(
    r"\b("
    r"tag|tage|daily|day|days"
    r"|woche|wochen|weekly|week|weeks"
    r"|monat|monate|monthly|month|months"
    r"|quartal|quartale|quarter|quarters|vierteljahr|vierteljahre"
    rf"|{_FACT_YEAR_UNIT_TOKEN}"
    rf"|{_FACT_HALF_YEAR_UNIT_TOKEN}"
    r")\b",
    re.IGNORECASE,
)
_FACT_HALF_YEAR_UNIT_RE = re.compile(rf"\b{_FACT_HALF_YEAR_UNIT_TOKEN}\b", re.IGNORECASE)
_FACT_YEAR_UNIT_RE = re.compile(rf"\b{_FACT_YEAR_UNIT_TOKEN}\b", re.IGNORECASE)
_FACT_MONTH_VALUE_PATTERNS = (
    ("01", re.compile(r"\bjan(?:uary|uar)?\b", re.IGNORECASE)),
    ("02", re.compile(r"\bfeb(?:ruary|ruar)?\b", re.IGNORECASE)),
    ("03", re.compile(rf"\b{_FACT_MARCH_TOKEN}\b", re.IGNORECASE)),
    ("04", re.compile(r"\bapr(?:il)?\b", re.IGNORECASE)),
    ("05", re.compile(r"\b(?:may|mai)\b", re.IGNORECASE)),
    ("06", re.compile(r"\bjun(?:e|i)?\b", re.IGNORECASE)),
    ("07", re.compile(r"\bjul(?:y|i)?\b", re.IGNORECASE)),
    ("08", re.compile(r"\baug(?:ust)?\b", re.IGNORECASE)),
    ("09", re.compile(r"\bsep(?:t|tember)?\b", re.IGNORECASE)),
    ("10", re.compile(r"\b(?:oct|okt)(?:ober)?\b", re.IGNORECASE)),
    ("11", re.compile(r"\bnov(?:ember)?\b", re.IGNORECASE)),
    ("12", re.compile(r"\b(?:dec|dez)(?:ember)?\b", re.IGNORECASE)),
)
_GENERIC_PERIOD_KEYS = {
    "day",
    "week",
    "month",
    "quarter",
    "half_year",
    "year",
    "per_day",
    "per_week",
    "per_month",
    "per_quarter",
    "per_half_year",
    "per_year",
    "total_day",
    "total_week",
    "total_month",
    "total_quarter",
    "total_half_year",
    "total_year",
}


def _cell_text_for_fact(cell: dict) -> str:
    """Return normalized display text for canonical fact derivation."""
    return _normalize_caption_text(_safe_str(cell.get("raw_value_text")) or _safe_str(cell.get("cached_value_text")) or "")


def _period_text_for_fact(cell: Optional[dict]) -> str:
    """Return period-friendly display text, preferring cached values for formula cells."""
    if not cell:
        return ""
    raw_text = _normalize_caption_text(_safe_str(cell.get("raw_value_text")) or "")
    cached_text = _normalize_caption_text(_safe_str(cell.get("cached_value_text")) or "")
    if raw_text and _looks_formula_like_text(raw_text) and cached_text:
        return cached_text
    return raw_text or cached_text


def _is_fact_text_candidate(text: str) -> bool:
    """Return True when text can act as a row label or header in the fact layer."""
    if not text:
        return False
    if len(text) > 120:
        return False
    if re.fullmatch(r"[-–—_/.:,;()]+", text):
        return False
    return True


def _normalize_fact_label(text: str) -> str:
    """Normalize a label into a stable canonicalization seed."""
    cleaned = re.sub(
        r"^\s*(?:(?:\(\s*\d{1,3}\s*\)|\d{1,3}(?!\d)[.)-]?|[ivxlcdm]{1,5}[.)-]?)\s*)+",
        "",
        (text or "").strip(),
        flags=re.IGNORECASE,
    ).casefold()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"[^\w\säöüß&/+.-]", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _load_confirmed_label_mappings(
    conn: sqlite3.Connection,
) -> dict[tuple[str, str, str], str]:
    """Load explicit user-confirmed label mappings for reuse on later ingests."""
    rows = conn.execute(
        """
        SELECT
            label_normalized,
            header_text_normalized,
            section_title_normalized,
            canonical_label
        FROM confirmed_label_mappings
        WHERE TRIM(COALESCE(label_normalized, '')) <> ''
          AND TRIM(COALESCE(canonical_label, '')) <> ''
        """
    ).fetchall()
    mappings: dict[tuple[str, str, str], str] = {}
    for row in rows:
        key = (
            str(row[0] or "").strip(),
            str(row[1] or "").strip(),
            str(row[2] or "").strip(),
        )
        canonical_label = str(row[3] or "").strip()
        if not key[0] or not canonical_label:
            continue
        mappings[key] = canonical_label
    return mappings


def _resolve_confirmed_canonical_label(
    confirmed_label_mappings: dict[tuple[str, str, str], str] | None,
    label_text: str,
    header_text: str = "",
    section_title: str = "",
) -> str:
    """Return a confirmed canonical label when an exact or explicit generic mapping exists."""
    if not confirmed_label_mappings:
        return ""

    label_normalized = _normalize_fact_label(label_text)
    if not label_normalized:
        return ""

    header_normalized = _normalize_fact_label(header_text)
    section_normalized = _normalize_fact_label(section_title)
    exact_key = (label_normalized, header_normalized, section_normalized)
    generic_key = (label_normalized, "", "")

    for key in (exact_key, generic_key):
        canonical_label = str(confirmed_label_mappings.get(key, "") or "").strip()
        if canonical_label:
            return canonical_label
    return ""


def confirm_canonical_label_mapping(
    file_path: str,
    sheet_name: str,
    source_cell_ref: str,
    db_path: str | None = None,
) -> dict[str, str]:
    """Persist one explicit user-confirmed canonical label mapping for later reuse."""
    resolved_file_path = str(Path(file_path).expanduser().resolve())
    sheet_name = str(sheet_name or "").strip()
    source_cell_ref = str(source_cell_ref or "").strip()
    if not sheet_name or not source_cell_ref:
        raise ValueError("Blattname und Quellzelle sind fuer die Bestaetigung erforderlich.")

    conn = get_db_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT
                file_name,
                label_text,
                header_text,
                section_title,
                canonical_label,
                label_normalized
            FROM workbook_canonical_facts
            WHERE file_path = ?
              AND sheet_name = ?
              AND source_cell_ref = ?
            """,
            (resolved_file_path, sheet_name, source_cell_ref),
        ).fetchone()
        if row is None:
            raise ValueError("Kein kanonischer Fakt fuer diese Datei, dieses Blatt und diese Quellzelle gefunden.")

        file_name = str(row[0] or "").strip()
        label_text = str(row[1] or "").strip()
        header_text = str(row[2] or "").strip()
        section_title = str(row[3] or "").strip()
        canonical_label = str(row[4] or "").strip()
        label_normalized = str(row[5] or "").strip() or _normalize_fact_label(label_text)

        if not label_normalized or not canonical_label:
            raise ValueError("Die gewaehlte Fakt-Zuordnung kann nicht bestaetigt werden.")

        confirmed_at = datetime.now().isoformat()
        conn.execute(
            """
            INSERT OR REPLACE INTO confirmed_label_mappings (
                label_normalized,
                header_text_normalized,
                section_title_normalized,
                canonical_label,
                source_label_text,
                source_header_text,
                source_section_title,
                source_file_name,
                source_sheet_name,
                source_cell_ref,
                confirmed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                label_normalized,
                _normalize_fact_label(header_text),
                _normalize_fact_label(section_title),
                canonical_label,
                label_text,
                header_text,
                section_title,
                file_name,
                sheet_name,
                source_cell_ref,
                confirmed_at,
            ),
        )
        conn.commit()
        return {
            "label_normalized": label_normalized,
            "canonical_label": canonical_label,
            "sheet_name": sheet_name,
            "source_cell_ref": source_cell_ref,
        }
    finally:
        conn.close()


def _compose_canonical_fact_label(
    label_text: str,
    header_text: str = "",
    section_title: str = "",
    period_text: str = "",
    year_hint: str = "",
    quarter_hint: str = "",
) -> str:
    """Build a reusable canonical fact label from row, header, and section context."""
    parts: list[str] = []
    for text in (label_text, header_text, section_title, period_text, quarter_hint, year_hint):
        normalized = _normalize_fact_label(text)
        if not normalized or normalized in parts:
            continue
        parts.append(normalized)
    return " | ".join(parts[:6])


def _merged_range_covers_column(cell: dict, target_column: int) -> bool:
    """Return True when a merged anchor spans the target column."""
    merged_range = cell.get("merged_range") or ""
    if not merged_range:
        return False
    try:
        min_col, _, max_col, _ = range_boundaries(merged_range)
    except ValueError:
        return False
    return min_col <= target_column <= max_col


def _extract_currency_hint(*texts: str) -> str:
    """Extract a compact currency/unit hint from nearby texts."""
    for text in texts:
        if not text:
            continue
        match = _FACT_CURRENCY_RE.search(text)
        if not match:
            continue
        token = match.group(0).strip()
        if token == "$":
            return "USD"
        if token == "£":
            return "GBP"
        if token == "€":
            return "EUR"
        return token.upper()
    return ""


def _expand_short_year_hint(token: str) -> str:
    """Convert a two-digit fiscal year token into a four-digit year."""
    if not token or len(token) != 2 or not token.isdigit():
        return ""
    year_value = int(token)
    century = 1900 if year_value >= 70 else 2000
    return str(century + year_value)


def _extract_year_hint(*texts: str) -> str:
    """Extract a concrete year hint from period-related text."""
    joined = " | ".join(text for text in texts if text)
    if not joined:
        return ""
    year_match = _FACT_YEAR_RE.search(joined)
    if year_match:
        return year_match.group(1)
    short_fiscal_match = _FACT_SHORT_FISCAL_YEAR_RE.search(joined)
    if short_fiscal_match:
        return _expand_short_year_hint(short_fiscal_match.group(1))
    return ""


def _extract_period_hints(*texts: str) -> tuple[str, str]:
    """Extract year and quarter hints from header/section text."""
    joined = " | ".join(text for text in texts if text)
    year_hint = _extract_year_hint(joined)
    quarter_hint = _extract_quarter_token(joined)
    return year_hint, quarter_hint


def _extract_quarter_token(*texts: str) -> str:
    """Return a normalized quarter token such as Q1 when present."""
    joined = " | ".join(text for text in texts if text)
    if not joined:
        return ""
    direct_match = _FACT_QUARTER_RE.search(joined)
    if direct_match:
        return direct_match.group(1).upper()
    value_match = _FACT_QUARTER_VALUE_RE.search(joined)
    if not value_match:
        return ""
    quarter_value = next((group for group in value_match.groups() if group), "")
    return f"Q{quarter_value}" if quarter_value else ""


def _extract_half_year_token(*texts: str) -> str:
    """Return a normalized half-year token such as H1 when present."""
    joined = " | ".join(text for text in texts if text)
    if not joined:
        return ""
    direct_match = _FACT_HALF_RE.search(joined)
    if direct_match:
        token = direct_match.group(1).upper()
        if token.startswith("HY"):
            return f"H{token[-1]}"
        return token
    value_match = _FACT_HALF_VALUE_RE.search(joined)
    if not value_match:
        return ""
    half_value = next((group for group in value_match.groups() if group), "")
    return f"H{half_value}" if half_value else ""


def _extract_month_token(*texts: str, year_hint: str = "") -> tuple[str, str]:
    """Return a normalized month token plus any attached year."""
    joined = " | ".join(text for text in texts if text)
    if not joined:
        return "", ""

    year_month_match = _FACT_YEAR_MONTH_RE.search(joined)
    if year_month_match:
        return year_month_match.group(1), year_month_match.group(2).zfill(2)

    month_year_match = _FACT_MONTH_YEAR_RE.search(joined)
    if month_year_match:
        return month_year_match.group(2), month_year_match.group(1).zfill(2)

    resolved_year = year_hint or _extract_year_hint(joined)
    for month_value, pattern in _FACT_MONTH_VALUE_PATTERNS:
        if pattern.search(joined):
            return resolved_year, month_value
    return "", ""


def _normalize_period_semantics(
    *,
    period_text: str = "",
    context_text: str = "",
    label_text: str = "",
    header_text: str = "",
    section_title: str = "",
    year_hint: str = "",
    quarter_hint: str = "",
) -> tuple[str, str]:
    """Map raw period wording into a normalized grain and key."""
    joined = " | ".join(
        text
        for text in (period_text, context_text, label_text, header_text, section_title, quarter_hint, year_hint)
        if text
    )
    joined_folded = joined.casefold()
    primary_signal = " | ".join(text for text in (period_text, context_text, label_text, header_text) if text)
    focused_signal = " | ".join(text for text in (period_text, context_text, header_text) if text)
    derived_year_hint, derived_quarter_hint = _extract_period_hints(joined)
    focused_year_hint, _ = _extract_period_hints(focused_signal)
    year_hint = year_hint or derived_year_hint
    quarter_hint = (quarter_hint or derived_quarter_hint).upper()
    half_hint = _extract_half_year_token(joined)
    month_year_hint, month_token = _extract_month_token(joined, year_hint=year_hint)
    specific_year_hint = focused_year_hint or _extract_year_hint(focused_signal)

    grain = ""
    base_key = ""
    if month_token:
        grain = "month"
        if month_year_hint and not specific_year_hint:
            month_year_hint = ""
        base_key = f"{month_year_hint}_m{month_token}" if month_year_hint else f"m{month_token}"
    elif quarter_hint or re.search(r"\b(q[1-4]|quartal|quarter|quarters)\b", joined_folded, re.IGNORECASE):
        grain = "quarter"
        quarter_value = quarter_hint[-1] if quarter_hint else ""
        if quarter_value:
            base_key = f"{specific_year_hint}_q{quarter_value}" if specific_year_hint else f"q{quarter_value}"
        else:
            base_key = f"{specific_year_hint}_quarter" if specific_year_hint else "quarter"
    elif half_hint or _FACT_HALF_RE.search(joined) or _FACT_HALF_YEAR_UNIT_RE.search(joined):
        grain = "half_year"
        half_value = half_hint[-1] if half_hint else ""
        if half_value:
            base_key = f"{specific_year_hint}_h{half_value}" if specific_year_hint else f"h{half_value}"
        else:
            base_key = f"{specific_year_hint}_half_year" if specific_year_hint else "half_year"
    elif re.search(r"\b(monat|monate|monthly|month|months)\b", joined_folded, re.IGNORECASE):
        grain = "month"
        base_key = f"{year_hint}_month" if year_hint else "month"
    elif re.search(r"\b(woche|wochen|weekly|week|weeks)\b", joined_folded, re.IGNORECASE):
        grain = "week"
        base_key = "week"
    elif re.search(r"\b(tag|tage|daily|day|days)\b", joined_folded, re.IGNORECASE):
        grain = "day"
        base_key = "day"
    elif year_hint or _FACT_YEAR_UNIT_RE.search(joined):
        grain = "year"

    if not grain:
        return "", ""
    if grain == "year" and not base_key:
        base_key = specific_year_hint or "year"

    if _FACT_PER_PERIOD_RE.search(primary_signal):
        return grain, f"per_{base_key or grain}"
    if _FACT_PERIOD_TOTAL_RE.search(primary_signal):
        return grain, f"total_{base_key or grain}"
    return grain, base_key or grain


def _period_marker_strength(text: str) -> float:
    """Score how strongly a text fragment identifies a reporting period."""
    if not text:
        return 0.0
    score = 0.0
    if _extract_year_hint(text):
        score += 1.0
    if _FACT_QUARTER_RE.search(text):
        score += 1.2
    if _FACT_HALF_RE.search(text):
        score += 1.0
    if _FACT_PERIOD_UNIT_RE.search(text):
        score += 0.6
    if _contains_period_marker(text):
        score += 0.4
    if re.search(r"\b(actual|budget|forecast|plan|ist|vorjahr|current|prior)\b", text, re.IGNORECASE):
        score += 0.25
    return score


def _column_overlap_fraction(
    left_a: int,
    right_a: int,
    left_b: int,
    right_b: int,
) -> float:
    """Return the fraction of horizontal overlap between two column ranges."""
    overlap = max(0, min(right_a, right_b) - max(left_a, left_b) + 1)
    span = max(1, min(right_a - left_a + 1, right_b - left_b + 1))
    return overlap / span


def _column_gap(
    left_a: int,
    right_a: int,
    left_b: int,
    right_b: int,
) -> int:
    """Return the number of empty columns between two ranges."""
    if right_a < left_b:
        return left_b - right_a - 1
    if right_b < left_a:
        return left_a - right_b - 1
    return 0


def _derive_section_title(
    block_row: tuple,
    region_row: tuple,
    region_rows: list[tuple],
    sheet_cells: list[dict],
) -> str:
    """Choose the best available section/title context for one fact block."""
    block_id = block_row[3]
    min_row = int(block_row[5])
    min_column = int(block_row[7])
    max_column = int(block_row[8])
    block_caption = _normalize_caption_text(block_row[10] or "")
    region_caption = _normalize_caption_text(region_row[11] or "")

    candidates: list[tuple[float, str]] = []

    def add_candidate(text: str, score: float) -> None:
        normalized = _normalize_caption_text(text)
        if not _is_caption_text_candidate(normalized):
            return
        candidates.append((score, normalized))

    add_candidate(region_caption, 1.4)
    add_candidate(block_caption, 1.25)

    for prior_region in region_rows:
        if prior_region[4] == block_id:
            continue
        prior_max_row = int(prior_region[8])
        if prior_max_row >= min_row:
            continue
        prior_min_column = int(prior_region[9])
        prior_max_column = int(prior_region[10])
        overlap = _column_overlap_fraction(
            prior_min_column,
            prior_max_column,
            min_column,
            max_column,
        )

        region_kind = str(prior_region[5] or "")
        if overlap <= 0:
            gap = _column_gap(prior_min_column, prior_max_column, min_column, max_column)
            if region_kind != "title_band" or prior_max_column >= min_column or gap > 4:
                continue
            horizontal_signal = max(0.25, 0.85 - (gap * 0.15))
        else:
            horizontal_signal = overlap

        distance = max(1, min_row - prior_max_row)
        kind_bonus = {
            "title_band": 1.15,
            "note_region": 0.8,
            "header_band": 0.45,
            "period_header_band": 0.35,
            "mixed_region": 0.2,
        }.get(region_kind, 0.0)
        if kind_bonus <= 0:
            continue
        if distance > (10 if region_kind in {"title_band", "note_region"} else 5):
            continue

        add_candidate(
            str(prior_region[11] or ""),
            kind_bonus + horizontal_signal - (distance * 0.08),
        )

    nearby_rows: dict[int, list[dict]] = {}
    for cell in sheet_cells:
        if max(1, min_row - 4) <= cell["row_index"] < min_row and min_column <= cell["column_index"] <= max_column:
            nearby_rows.setdefault(cell["row_index"], []).append(cell)

    for row_index, row_cells in nearby_rows.items():
        row_caption, _, caption_score = _caption_candidate_from_cells(row_cells)
        if not row_caption:
            continue
        distance = max(1, min_row - row_index)
        add_candidate(row_caption, 0.55 + caption_score - (distance * 0.12))

    if not candidates:
        return ""

    candidates.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
    return candidates[0][1]


def _derive_period_context(
    *,
    value_cell: dict,
    label_cell: Optional[dict],
    label_text: str,
    header_cell: Optional[dict],
    block_cells: list[dict],
    row_cells: list[dict],
    sheet_cells: list[dict],
    region_rows: list[tuple],
    block_row: tuple,
    section_title: str,
    block_caption: str,
    inherited_period_text: str = "",
    inherited_period_cell_ref: str = "",
    inherited_year_hint: str = "",
    inherited_quarter_hint: str = "",
    inherited_context_text: str = "",
) -> tuple[str, str, str, str, str]:
    """Choose the strongest period context for one fact value."""
    min_row = int(block_row[5])
    min_column = int(block_row[7])
    max_column = int(block_row[8])
    value_row = int(value_cell["row_index"])
    value_column = int(value_cell["column_index"])
    block_id = block_row[3]

    candidates: list[tuple[float, str, str]] = []

    def add_candidate(text: str, ref: str, score: float) -> None:
        normalized = _normalize_caption_text(text)
        if not normalized or not _contains_period_marker(normalized):
            return
        candidates.append((score + _period_marker_strength(normalized), normalized, ref))

    if header_cell:
        add_candidate(_period_text_for_fact(header_cell), header_cell["cell_ref"], 1.2)

    if label_text:
        add_candidate(label_text, label_cell["cell_ref"] if label_cell else "", 0.7)

    if value_cell.get("formula_text"):
        add_candidate(_period_text_for_fact(value_cell), value_cell["cell_ref"], 0.9)

    for row_cell in row_cells:
        if row_cell["cell_ref"] == value_cell["cell_ref"]:
            continue
        if row_cell.get("formula_text"):
            continue
        text = _period_text_for_fact(row_cell)
        if not _contains_period_marker(text):
            continue
        numeric_penalty = 0.35 if _looks_numeric(text) else 0.0
        left_bonus = 0.15 if row_cell["column_index"] < value_column and not _looks_numeric(text) else 0.0
        score = 0.55 + left_bonus - numeric_penalty
        add_candidate(text, row_cell["cell_ref"], score)

    for cell in block_cells:
        if cell["row_index"] >= value_row:
            continue
        text = _period_text_for_fact(cell)
        if not _contains_period_marker(text):
            continue
        if _looks_numeric(text) and cell["row_index"] >= (min_row + 2):
            continue
        same_column = cell["column_index"] == value_column
        merged_match = _merged_range_covers_column(cell, value_column)
        if not same_column and not merged_match:
            continue
        distance = max(1, value_row - cell["row_index"])
        score = 0.8 + (0.25 if same_column else 0.0) - (distance * 0.08)
        add_candidate(text, cell["cell_ref"], score)

    for cell in sheet_cells:
        if not (max(1, min_row - 6) <= cell["row_index"] < min_row):
            continue
        if not (min_column <= cell["column_index"] <= max_column):
            continue
        text = _period_text_for_fact(cell)
        if not _contains_period_marker(text):
            continue
        same_column = cell["column_index"] == value_column
        merged_match = _merged_range_covers_column(cell, value_column)
        if not same_column and not merged_match and cell["row_index"] < (min_row - 2):
            continue
        distance = max(1, value_row - cell["row_index"])
        score = 0.65 + (0.2 if same_column else 0.0) - (distance * 0.07)
        add_candidate(text, cell["cell_ref"], score)

    for region in region_rows:
        if region[4] == block_id:
            continue
        prior_max_row = int(region[8])
        if prior_max_row >= min_row:
            continue
        overlap = _column_overlap_fraction(
            int(region[9]),
            int(region[10]),
            min_column,
            max_column,
        )
        if overlap <= 0:
            continue
        region_kind = str(region[5] or "")
        if region_kind not in {"period_header_band", "header_band", "title_band"}:
            continue
        distance = max(1, min_row - prior_max_row)
        if distance > 8:
            continue
        score = {"period_header_band": 1.1, "header_band": 0.7, "title_band": 0.45}[region_kind]
        add_candidate(str(region[11] or ""), str(region[6] or ""), score + overlap - (distance * 0.09))

    add_candidate(section_title, "", 0.25)
    add_candidate(block_caption, "", 0.2)

    if not candidates:
        year_hint, quarter_hint = _extract_period_hints(section_title, block_caption)
        if not (year_hint or quarter_hint) and (
            inherited_period_text or inherited_year_hint or inherited_quarter_hint
        ):
            return (
                inherited_period_text,
                inherited_period_cell_ref,
                inherited_year_hint,
                inherited_quarter_hint,
                inherited_context_text,
            )
        return "", "", year_hint, quarter_hint, ""

    candidates.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
    best_text, best_ref = candidates[0][1], candidates[0][2]
    context_parts: list[str] = []
    for _, candidate_text, _ in candidates[1:]:
        if candidate_text == best_text or candidate_text in context_parts:
            continue
        context_parts.append(candidate_text)
        if len(context_parts) >= 4:
            break
    year_hint, quarter_hint = _extract_period_hints(best_text, section_title, block_caption)
    return best_text, best_ref, year_hint, quarter_hint, " | ".join(context_parts)


def _classify_total_kind(
    *,
    label_text: str,
    header_text: str,
    section_title: str,
    block_caption: str,
    row_cells: list[dict],
    value_cell: dict,
) -> str:
    """Return a compact total classification for canonical fact rows."""
    row_context = " | ".join(
        _cell_text_for_fact(cell)
        for cell in row_cells
        if cell.get("normalized_number") is None and _cell_text_for_fact(cell)
    )
    row_signal = " | ".join(filter(None, [label_text, row_context]))
    if _FACT_SUBTOTAL_RE.search(row_signal):
        return "subtotal"
    if _FACT_EXPLICIT_TOTAL_RE.search(row_signal):
        return "explicit_total"

    section_signal = " | ".join(filter(None, [section_title, block_caption]))
    section_is_subtotal = bool(_FACT_SUBTOTAL_RE.search(section_signal))
    section_is_total = bool(_FACT_TOTAL_RE.search(section_signal))
    header_signal = header_text.casefold().strip()
    header_looks_unit_only = (
        not header_signal
        or header_signal == "euro"
        or header_signal in {"%", "prozent"}
        or "leistung" in header_signal
        or "faktor" in header_signal
        or bool(_FACT_CURRENCY_RE.search(header_text))
    )
    numeric_cells = sum(1 for cell in row_cells if cell.get("normalized_number") is not None)
    result_metric_signal = label_text or row_signal
    if (
        not row_signal
        and not label_text
        and header_looks_unit_only
        and section_is_total
        and value_cell.get("formula_text")
    ):
        return "subtotal" if section_is_subtotal else "section_total"
    if value_cell.get("font_bold") and numeric_cells >= 2 and value_cell.get("formula_text"):
        if not label_text and not header_text and section_title and not section_is_total:
            return ""
        if result_metric_signal and _FACT_RESULT_METRIC_RE.search(result_metric_signal):
            return ""
        return "heuristic_total"
    if not row_signal and section_is_total:
        if value_cell.get("font_bold") and value_cell.get("formula_text"):
            return "subtotal" if section_is_subtotal else "section_total"
    return ""


def _select_fact_label_cell(row_cells: list[dict], value_column: int) -> Optional[dict]:
    """Pick the nearest plausible label cell to the left of a numeric value."""
    candidates = []
    for cell in row_cells:
        if cell["column_index"] >= value_column:
            continue
        if cell.get("formula_text"):
            continue
        text = _cell_text_for_fact(cell)
        if not _is_fact_text_candidate(text):
            continue
        distance = value_column - cell["column_index"]
        text_score = 1.5 if re.search(r"[A-Za-zÄÖÜäöüß]", text) else 0.5
        candidates.append((-(distance), text_score, cell["column_index"], len(text), cell))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][4]


def _select_fact_header_cell(
    block_cells: list[dict],
    value_column: int,
    value_row: int,
    min_row: int,
) -> Optional[dict]:
    """Pick the closest header/period cell above a numeric value within a block."""
    candidates = []
    for cell in block_cells:
        if cell["row_index"] >= value_row or cell["row_index"] < min_row:
            continue
        if cell.get("formula_text"):
            continue
        text = _cell_text_for_fact(cell)
        if not _is_fact_text_candidate(text):
            continue

        same_column = cell["column_index"] == value_column
        merged_match = _merged_range_covers_column(cell, value_column)
        if not same_column and not merged_match:
            continue

        distance = value_row - cell["row_index"]
        period_bonus = 2.0 if _contains_period_marker(text) else 0.5
        same_col_bonus = 1.0 if same_column else 0.6
        score = period_bonus + same_col_bonus - (distance * 0.25)
        candidates.append((score, -distance, cell["row_index"], cell["column_index"], cell))

    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][4]


def _derive_canonical_fact_rows(
    file_path: str,
    file_name: str,
    sheet_name: str,
    sheet_cells: list[dict],
    block_rows: list[tuple],
    region_rows: list[tuple],
    confirmed_label_mappings: dict[tuple[str, str, str], str] | None = None,
) -> list[tuple]:
    """Derive a first-pass canonical financial fact layer from captured blocks."""
    if not sheet_cells or not block_rows:
        return []

    now = datetime.now().isoformat()
    region_by_block = {region_row[4]: region_row for region_row in region_rows}
    rows: list[tuple] = []

    for block_row in block_rows:
        block_id = block_row[3]
        region_row = region_by_block.get(block_id)
        if not region_row:
            continue

        region_kind = region_row[5]
        if region_kind in {"title_band", "header_band", "period_header_band", "note_region"}:
            continue

        min_row = int(block_row[5])
        max_row = int(block_row[6])
        min_column = int(block_row[7])
        max_column = int(block_row[8])
        block_caption = block_row[10] or ""
        region_id = region_row[3]
        region_confidence = float(region_row[17] or 0.0)
        section_title = _derive_section_title(block_row, region_row, region_rows, sheet_cells)

        block_cells = [
            cell
            for cell in sheet_cells
            if min_row <= cell["row_index"] <= max_row and min_column <= cell["column_index"] <= max_column
        ]
        row_lookup: dict[int, list[dict]] = {}
        for cell in block_cells:
            row_lookup.setdefault(cell["row_index"], []).append(cell)
        for row_cells in row_lookup.values():
            row_cells.sort(key=lambda item: item["column_index"])

        numeric_rows = sorted(
            int(cell["row_index"])
            for cell in block_cells
            if cell.get("normalized_number") is not None
        )
        first_numeric_row = numeric_rows[0] if numeric_rows else (max_row + 1)
        first_numeric_row_value_columns = {
            int(cell["column_index"])
            for cell in block_cells
            if cell.get("normalized_number") is not None and int(cell["row_index"]) == first_numeric_row
        }

        inherited_period_candidates: list[tuple[float, str, str, str, str]] = []
        if numeric_rows:
            same_block_candidates: list[tuple[float, str, str]] = []
            for cell in block_cells:
                cell_row = int(cell["row_index"])
                cell_column = int(cell["column_index"])
                include_same_row_lead_in = (
                    cell_row == first_numeric_row
                    and cell.get("normalized_number") is None
                    and any(value_column > cell_column for value_column in first_numeric_row_value_columns)
                )
                if cell_row > first_numeric_row or (
                    cell_row == first_numeric_row and not include_same_row_lead_in
                ):
                    continue
                text = _period_text_for_fact(cell)
                if not _contains_period_marker(text):
                    continue
                distance = 0.5 if include_same_row_lead_in else max(1, first_numeric_row - cell_row)
                same_block_candidates.append(
                    (
                        0.9 + _period_marker_strength(text) - (distance * 0.06),
                        text,
                        cell["cell_ref"],
                    )
                )

            if same_block_candidates:
                same_block_candidates.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
                best_text_score, best_text, best_ref = same_block_candidates[0]
                year_hint, quarter_hint = _extract_period_hints(best_text, section_title, block_caption)
                inherited_period_candidates.append(
                    (
                        1.05 + best_text_score,
                        best_text,
                        best_ref,
                        year_hint,
                        quarter_hint,
                    )
                )

        for prior_region in region_rows:
            if prior_region[4] == block_id:
                continue
            prior_max_row = int(prior_region[8])
            if prior_max_row >= min_row:
                continue
            region_kind = str(prior_region[5] or "")
            is_period_data_region = (
                region_kind == "data_region" and int(prior_region[12] or 0) == 1
            )
            if region_kind not in {"period_header_band", "header_band", "title_band"} and not is_period_data_region:
                continue

            prior_min_column = int(prior_region[9])
            prior_max_column = int(prior_region[10])
            overlap = _column_overlap_fraction(
                prior_min_column,
                prior_max_column,
                min_column,
                max_column,
            )
            gap = _column_gap(prior_min_column, prior_max_column, min_column, max_column)
            if is_period_data_region:
                if overlap <= 0 and gap > 1:
                    continue
            elif overlap <= 0 and gap > 6:
                continue

            distance = max(1, min_row - prior_max_row)
            if distance > (4 if is_period_data_region else 10):
                continue

            text_candidates: list[tuple[float, str, str]] = []
            region_caption = _normalize_caption_text(str(prior_region[11] or ""))
            if _contains_period_marker(region_caption):
                text_candidates.append(
                    (_period_marker_strength(region_caption), region_caption, str(prior_region[6] or ""))
                )

            prior_min_row = int(prior_region[7])
            for cell in sheet_cells:
                if not (
                    prior_min_row <= cell["row_index"] <= prior_max_row
                    and prior_min_column <= cell["column_index"] <= prior_max_column
                ):
                    continue
                text = _period_text_for_fact(cell)
                if not _contains_period_marker(text):
                    continue
                text_candidates.append(
                    (
                        _period_marker_strength(text)
                        + (0.15 if min_column <= cell["column_index"] <= max_column else 0.0),
                        text,
                        cell["cell_ref"],
                    )
                )

            if not text_candidates:
                continue

            text_candidates.sort(key=lambda item: (item[0], len(item[1])), reverse=True)
            best_text_score, best_text, best_ref = text_candidates[0]
            year_hint, quarter_hint = _extract_period_hints(best_text, section_title, block_caption)
            region_score = (
                0.95
                if is_period_data_region
                else {
                    "period_header_band": 1.2,
                    "header_band": 0.8,
                    "title_band": 0.45,
                }[region_kind]
            )
            horizontal_signal = overlap if overlap > 0 else max(0.2, 0.55 - (gap * 0.08))
            inherited_period_candidates.append(
                (
                    region_score + horizontal_signal + best_text_score - (distance * 0.08),
                    best_text,
                    best_ref,
                    year_hint,
                    quarter_hint,
                )
            )

        inherited_period_text = ""
        inherited_period_cell_ref = ""
        inherited_year_hint = ""
        inherited_quarter_hint = ""
        inherited_period_context_text = ""
        if inherited_period_candidates:
            inherited_period_candidates.sort(reverse=True)
            (
                _,
                inherited_period_text,
                inherited_period_cell_ref,
                inherited_year_hint,
                inherited_quarter_hint,
            ) = inherited_period_candidates[0]
            inherited_context_parts: list[str] = []
            for _, candidate_text, _, _, _ in inherited_period_candidates[1:]:
                if candidate_text == inherited_period_text or candidate_text in inherited_context_parts:
                    continue
                inherited_context_parts.append(candidate_text)
                if len(inherited_context_parts) >= 3:
                    break
            inherited_period_context_text = " | ".join(inherited_context_parts)

        for row_index, row_cells in sorted(row_lookup.items()):
            for value_cell in row_cells:
                if value_cell["normalized_number"] is None:
                    continue

                value_column = int(value_cell["column_index"])
                label_cell = _select_fact_label_cell(row_cells, value_column)
                header_cell = _select_fact_header_cell(block_cells, value_column, row_index, min_row)
                if header_cell is None:
                    neighborhood_cells = [
                        cell
                        for cell in sheet_cells
                        if max(1, min_row - 4) <= cell["row_index"] < row_index
                        and min_column <= cell["column_index"] <= max_column
                    ]
                    header_cell = _select_fact_header_cell(
                        neighborhood_cells,
                        value_column,
                        row_index,
                        max(1, min_row - 4),
                    )

                label_text = _cell_text_for_fact(label_cell) if label_cell else ""
                header_text = _cell_text_for_fact(header_cell) if header_cell else ""
                period_text, period_cell_ref, year_hint, quarter_hint, period_context_text = _derive_period_context(
                    value_cell=value_cell,
                    label_cell=label_cell,
                    label_text=label_text,
                    header_cell=header_cell,
                    block_cells=block_cells,
                    row_cells=row_cells,
                    sheet_cells=sheet_cells,
                    region_rows=region_rows,
                    block_row=block_row,
                    section_title=section_title,
                    block_caption=block_caption,
                    inherited_period_text=inherited_period_text,
                    inherited_period_cell_ref=inherited_period_cell_ref,
                    inherited_year_hint=inherited_year_hint,
                    inherited_quarter_hint=inherited_quarter_hint,
                    inherited_context_text=inherited_period_context_text,
                )
                if not period_text and not year_hint and not quarter_hint and (
                    inherited_period_text or inherited_year_hint or inherited_quarter_hint
                ):
                    period_text = inherited_period_text
                    period_cell_ref = inherited_period_cell_ref
                    year_hint = inherited_year_hint
                    quarter_hint = inherited_quarter_hint
                    period_context_text = inherited_period_context_text
                period_grain, period_key = _normalize_period_semantics(
                    period_text=period_text,
                    label_text=label_text,
                    header_text=header_text,
                    section_title=section_title,
                    year_hint=year_hint,
                    quarter_hint=quarter_hint,
                )
                if period_context_text and period_key in _GENERIC_PERIOD_KEYS:
                    refined_period_grain, refined_period_key = _normalize_period_semantics(
                        period_text=period_text,
                        context_text=period_context_text,
                        label_text=label_text,
                        header_text=header_text,
                        section_title=section_title,
                        year_hint=year_hint,
                        quarter_hint=quarter_hint,
                    )
                    if refined_period_key and refined_period_key not in _GENERIC_PERIOD_KEYS:
                        period_grain, period_key = refined_period_grain, refined_period_key

                if not label_text and _is_excluded_helper_header_text(header_text):
                    continue

                if not label_text and not _is_business_metric_header_text(header_text):
                    continue

                if (
                    not label_text
                    and not period_text
                    and _is_low_value_fact_header_text(header_text)
                    and (
                        _is_structural_section_context(section_title)
                        or _row_looks_unit_or_formatting_only(row_cells, value_cell)
                    )
                ):
                    continue

                if label_cell is None and not label_text:
                    same_row_sheet_cells = [
                        cell
                        for cell in sheet_cells
                        if cell["row_index"] == row_index and cell["column_index"] < value_column
                    ]
                    same_row_label_cell = _select_fact_label_cell(same_row_sheet_cells, value_column)
                    if same_row_label_cell is not None:
                        label_cell = same_row_label_cell
                        label_text = _cell_text_for_fact(label_cell)

                value_text = value_cell.get("cached_value_text") or value_cell.get("raw_value_text") or ""
                formula_text = value_cell.get("formula_text") or ""
                label_normalized = _normalize_fact_label(label_text)
                canonical_label = _resolve_confirmed_canonical_label(
                    confirmed_label_mappings,
                    label_text or label_normalized,
                    header_text=header_text,
                    section_title=section_title,
                ) or _compose_canonical_fact_label(
                    label_text=label_text or label_normalized,
                    header_text=header_text,
                    section_title=section_title,
                    period_text=period_text,
                    year_hint=year_hint,
                    quarter_hint=quarter_hint,
                )
                currency_hint = _extract_currency_hint(label_text, header_text, section_title, value_text)
                total_kind = _classify_total_kind(
                    label_text=label_text,
                    header_text=header_text,
                    section_title=section_title,
                    block_caption=block_caption,
                    row_cells=row_cells,
                    value_cell=value_cell,
                )
                is_total = 1 if total_kind else 0
                is_formula = 1 if formula_text else 0
                flagged = 0 if label_text else 1

                confidence = 0.35 + (region_confidence * 0.4)
                if label_text:
                    confidence += 0.18
                if header_text:
                    confidence += 0.09
                if period_text:
                    confidence += 0.08
                if is_formula:
                    confidence += 0.03
                if flagged:
                    confidence -= 0.18
                confidence = max(0.05, min(0.98, round(confidence, 4)))

                fact_id = f"{block_id}__{value_cell['cell_ref']}"
                rows.append(
                    (
                        file_path,
                        file_name,
                        sheet_name,
                        fact_id,
                        region_id,
                        block_id,
                        row_index,
                        value_column,
                        value_cell["cell_ref"],
                        label_text,
                        canonical_label,
                        label_normalized,
                        label_cell["cell_ref"] if label_cell else "",
                        header_text,
                        header_cell["cell_ref"] if header_cell else "",
                        period_text,
                        period_cell_ref,
                        period_grain,
                        period_key,
                        year_hint,
                        quarter_hint,
                        section_title,
                        currency_hint,
                        value_cell["normalized_number"],
                        value_text,
                        formula_text,
                        total_kind,
                        is_total,
                        is_formula,
                        flagged,
                        confidence,
                        now,
                    )
                )

    return rows


def _select_fact_label_cell(row_cells: list[dict], value_column: int) -> Optional[dict]:
    """Override: prefer textual row labels over nearby numeric cells."""
    alpha_candidates = []
    fallback_candidates = []
    for cell in row_cells:
        if cell["column_index"] >= value_column:
            continue
        if cell.get("formula_text"):
            continue
        text = _cell_text_for_fact(cell)
        if not _is_fact_text_candidate(text):
            continue
        score_tuple = (
            -(value_column - cell["column_index"]),
            len(text),
            -cell["column_index"],
            cell,
        )
        if re.search(r"[A-Za-zÄÖÜäöüß]", text):
            alpha_candidates.append(score_tuple)
        elif not _looks_numeric(text):
            fallback_candidates.append(score_tuple)
    candidates = alpha_candidates or fallback_candidates
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][3]


def _is_unit_only_header_text(text: str) -> bool:
    """Return True for low-signal unit headers like EUR or %."""
    normalized = (text or "").strip().casefold()
    if not normalized:
        return False
    if normalized.startswith("in "):
        normalized = normalized[3:].strip()
    return normalized in {"%", "prozent", "eur", "usd", "gbp", "chf", "teur", "keur", "tusd"}


def _is_low_value_fact_header_text(text: str) -> bool:
    """Return True when a header only conveys units or presentation context."""
    normalized = _normalize_caption_text(text).casefold()
    if not normalized:
        return True
    return (
        _is_unit_only_header_text(normalized)
        or normalized in {"euro", "% v. leistung", "ant. in %"}
    )


def _is_excluded_helper_header_text(text: str) -> bool:
    """Return True for helper/control headers that should never become canonical facts."""
    normalized = _normalize_caption_text(text).casefold()
    if not normalized:
        return False
    return (
        normalized in {"kontrolle", "faktor", "euro / faktor"}
        or "faktor" in normalized
        or "kontrolle" in normalized
    )


def _is_business_metric_header_text(text: str) -> bool:
    """Return True when a header looks like a real business metric header."""
    normalized = _normalize_caption_text(text).casefold()
    if not normalized or _is_excluded_helper_header_text(normalized):
        return False
    if _FACT_CURRENCY_RE.search(text) or "%" in normalized:
        return True
    metric_tokens = (
        "umsatz",
        "erlös",
        "erloes",
        "revenue",
        "sales",
        "kosten",
        "cost",
        "expense",
        "aufwand",
        "profit",
        "marge",
        "margin",
        "preis",
        "price",
        "rate",
        "satz",
        "wert",
        "value",
        "summe",
        "total",
    )
    return any(token in normalized for token in metric_tokens)


def _is_structural_section_context(text: str) -> bool:
    """Return True for empty or structural section titles that add little business meaning."""
    normalized = _normalize_caption_text(text).casefold()
    if not normalized:
        return True
    if _is_low_value_fact_header_text(normalized):
        return True
    structural_tokens = (
        "button",
        "detailinformationen",
        "ermittlung der kalkulationssätze",
        "nach aufteilung auf leistungsarten",
        "nach umlage der kalk",
        "anteile std-v",
        "anteile wdl-v",
    )
    return any(token in normalized for token in structural_tokens)


def _row_looks_unit_or_formatting_only(row_cells: list[dict], value_cell: dict) -> bool:
    """Return True when a numeric row carries no meaningful text beyond units/formatting."""
    row_texts = []
    for cell in row_cells:
        if cell["cell_ref"] == value_cell["cell_ref"]:
            continue
        if cell.get("normalized_number") is not None:
            continue
        text = _cell_text_for_fact(cell)
        if not text or _looks_numeric(text) or _looks_formula_like_text(text):
            continue
        row_texts.append(text)
    if not row_texts:
        return True
    return all(
        _is_low_value_fact_header_text(text) or _is_structural_section_context(text)
        for text in row_texts
    )


def _select_fact_header_cell(
    block_cells: list[dict],
    value_column: int,
    value_row: int,
    min_row: int,
) -> Optional[dict]:
    """Override: require non-numeric header text unless it carries a period marker."""
    candidates = []
    for cell in block_cells:
        if cell["row_index"] >= value_row or cell["row_index"] < min_row:
            continue
        if cell.get("formula_text"):
            continue
        text = _cell_text_for_fact(cell)
        if not _is_fact_text_candidate(text):
            continue
        if _looks_numeric(text) and not _contains_period_marker(text):
            continue
        if _looks_numeric(text) and _contains_period_marker(text) and cell["row_index"] > (min_row + 2):
            continue

        same_column = cell["column_index"] == value_column
        merged_match = _merged_range_covers_column(cell, value_column)
        if not same_column and not merged_match:
            continue

        distance = value_row - cell["row_index"]
        period_bonus = 2.0 if _contains_period_marker(text) else 0.5
        same_col_bonus = 1.0 if same_column else 0.6
        unit_penalty = 0.9 if _is_unit_only_header_text(text) else 0.0
        score = period_bonus + same_col_bonus - (distance * 0.25) - unit_penalty
        candidates.append((score, -distance, cell["row_index"], cell["column_index"], cell))

    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][4]


def _build_row_profile_rows(
    file_path: str,
    file_name: str,
    sheet_name: str,
    sheet_cells: list[dict],
    hidden_rows: set[int],
) -> list[tuple]:
    """Summarize each populated row to support later spatial scanning."""
    row_buckets: dict[int, list[dict]] = {}
    for cell in sheet_cells:
        row_buckets.setdefault(cell["row_index"], []).append(cell)

    now = datetime.now().isoformat()
    rows: list[tuple] = []
    for row_index in sorted(row_buckets):
        cells = row_buckets[row_index]
        text_cells = sum(
            1
            for cell in cells
            if (cell["raw_value_text"] or cell["cached_value_text"]) and cell["normalized_number"] is None
        )
        numeric_cells = sum(1 for cell in cells if cell["normalized_number"] is not None)
        formula_cells = sum(1 for cell in cells if cell["formula_text"])
        merged_cells = sum(1 for cell in cells if cell["is_merged"])
        bold_cells = sum(1 for cell in cells if cell["font_bold"])
        caption_candidate, _, _ = _caption_candidate_from_cells(
            sorted(cells, key=lambda item: item["column_index"])
        )
        rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                row_index,
                len(cells),
                text_cells,
                numeric_cells,
                formula_cells,
                merged_cells,
                bold_cells,
                1 if row_index in hidden_rows else 0,
                _dominant_value_kind(text_cells, numeric_cells, formula_cells),
                caption_candidate,
                now,
            )
        )
    return rows


def _build_column_profile_rows(
    file_path: str,
    file_name: str,
    sheet_name: str,
    sheet_cells: list[dict],
) -> list[tuple]:
    """Summarize each populated column to support later spatial scanning."""
    column_buckets: dict[int, list[dict]] = {}
    for cell in sheet_cells:
        column_buckets.setdefault(cell["column_index"], []).append(cell)

    now = datetime.now().isoformat()
    rows: list[tuple] = []
    for column_index in sorted(column_buckets):
        cells = column_buckets[column_index]
        text_cells = sum(
            1
            for cell in cells
            if (cell["raw_value_text"] or cell["cached_value_text"]) and cell["normalized_number"] is None
        )
        numeric_cells = sum(1 for cell in cells if cell["normalized_number"] is not None)
        formula_cells = sum(1 for cell in cells if cell["formula_text"])
        merged_cells = sum(1 for cell in cells if cell["is_merged"])
        top_cells = sorted(cells, key=lambda item: item["row_index"])[:3]
        header_candidate, _, _ = _caption_candidate_from_cells(top_cells)
        rows.append(
            (
                file_path,
                file_name,
                sheet_name,
                column_index,
                get_column_letter(column_index),
                len(cells),
                text_cells,
                numeric_cells,
                formula_cells,
                merged_cells,
                _dominant_value_kind(text_cells, numeric_cells, formula_cells),
                header_candidate,
                now,
            )
        )
    return rows


def reset_period_debug_sample() -> None:
    """Reset the aggregated period debug sample file at the start of a regression run."""
    _period_debug_sample_path().write_text(
        "\n".join(
            [
                "Period Debug Sample",
                "===================",
                f"global_sample_cap: {PERIOD_DEBUG_SAMPLE_LIMIT}",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _current_period_debug_sample_count() -> int:
    if not _period_debug_sample_path().exists():
        return 0
    count = 0
    for line in _period_debug_sample_path().read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            count += 1
    return count


def is_empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _append_period_debug_sample(conn: sqlite3.Connection, file_path: str) -> None:
    """Append missing-period facts into one run-wide debug sample file."""
    if not _period_debug_sample_path().exists():
        reset_period_debug_sample()

    existing_count = _current_period_debug_sample_count()
    remaining = PERIOD_DEBUG_SAMPLE_LIMIT - existing_count
    if remaining <= 0:
        return

    rows = conn.execute(
        """
        SELECT
            file_name,
            file_path,
            sheet_name,
            label_text,
            header_text,
            section_title,
            period_text,
            period_grain,
            period_key,
            year_hint,
            quarter_hint
        FROM workbook_canonical_facts
        WHERE file_path = ?
        ORDER BY sheet_name, row_index, column_index, fact_id
        """,
        (file_path,),
    ).fetchall()

    if not rows:
        return

    lines: list[str] = []
    sample_count = 0
    for row in rows:
        period_grain = row[7]
        period_key = row[8]
        if not (is_empty(period_grain) or is_empty(period_key)):
            continue
        sample_count += 1
        if sample_count > remaining:
            break
        lines.extend(
            [
                f"[{existing_count + sample_count}]",
                f"file_name: {row[0] or ''}",
                f"file_path: {row[1] or file_path}",
                f"sheet_name: {row[2] or ''}",
                f"label_text: {row[3] or ''}",
                f"header_text: {row[4] or ''}",
                f"section_title: {row[5] or ''}",
                f"period_text: {row[6] or ''}",
                f"year_hint: {row[9] or ''}",
                f"quarter_hint: {row[10] or ''}",
                "",
            ]
        )

    if not lines:
        return

    with _period_debug_sample_path().open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def _plan_streamed_formula_capture(
    values_load_path: str | Path,
    sheet_names: list[str],
    oversized_sheets: set[str],
    formula_row_cap: int | None,
) -> dict[str, dict]:
    """Stream formula texts per sheet with bounded memory (trust repair 2.4).

    Used when at least one sheet exceeds the formula row cap: a read-only
    openpyxl pass collects ``=``-formulas per sheet - up to the cap for
    oversized sheets (``PARTIAL``), fully for the others (``COMPLETE``) -
    instead of skipping formula capture for the whole workbook. Worksheet
    extras (merged ranges, comments, styles) are not available in read-only
    mode; the old skip lost those too, but the formulas now survive.
    """
    try:
        wb_ro = openpyxl.load_workbook(values_load_path, data_only=False, read_only=True)
    except Exception as exc:
        reason_de = (
            f"Formeln konnten nicht geladen werden ({exc}). "
            "Der Import wurde nur mit Werten fortgesetzt."
        )
        return {name: {"mode": "none", "reason_de": reason_de} for name in sheet_names}
    plans: dict[str, dict] = {}
    try:
        for sheet_name in sheet_names:
            is_oversized = sheet_name in oversized_sheets
            max_row = formula_row_cap if is_oversized else None
            formula_map: dict[str, str] = {}
            try:
                ws = wb_ro[sheet_name]
                for row in ws.iter_rows(min_row=1, max_row=max_row):
                    for cell in row:
                        value = getattr(cell, "value", None)
                        if isinstance(value, str) and value.startswith("="):
                            formula_map[f"{get_column_letter(cell.column)}{cell.row}"] = value
            except Exception as exc:
                plans[sheet_name] = {
                    "mode": "none",
                    "reason_de": f"Formeln konnten nicht gelesen werden ({exc}).",
                }
                continue
            plans[sheet_name] = {
                "mode": "map",
                "formulas": formula_map,
                "partial": is_oversized,
                "rows_scanned": int(max_row or 0),
                "row_cap": formula_row_cap,
            }
    finally:
        try:
            wb_ro.close()
        except Exception:
            pass
    return plans


def capture_lossless_workbook_snapshot(
    conn: sqlite3.Connection,
    file_path: str,
    file_name: str,
    file_hash: str,
    sheet_names: list[str],
    values_load_path: str | Path,
    wb_formulas: openpyxl.Workbook | None,
    formula_capture_plans: dict[str, dict] | None = None,
) -> tuple[dict[str, int], dict[str, str]]:
    """Persist a lossless workbook snapshot before any derived ingestion begins.

    Returns ``(snapshot_counts, incomplete_sheets)``. Sheets are captured
    fully; when a row cap is configured (trust repair 2.1) an oversized sheet
    is not captured at all — it is recorded as ``INCOMPLETE`` in
    ``sheet_ingest_status`` with a German reason and returned in
    ``incomplete_sheets`` (no partial data, no middle state).

    Formula capture (trust repair 2.4) follows ``formula_capture_plans`` per
    sheet (``full`` worksheet, streamed formula ``map``, or ``none``) and the
    outcome is persisted per sheet in ``sheet_formula_status`` as
    ``COMPLETE | PARTIAL | NOT_LOADED``.
    """
    ensure_lossless_tables(conn)
    confirmed_label_mappings = _load_confirmed_label_mappings(conn)
    formula_capture_plans = formula_capture_plans or {}
    schema_row_cap = get_schema_row_cap()
    incomplete_sheets: dict[str, str] = {}
    snapshot_counts = {
        "sheet_count": len(sheet_names),
        "defined_name_count": 0,
        "excel_table_count": 0,
        "merged_range_count": 0,
        "block_count": 0,
        "non_empty_cell_count": 0,
        "formula_cell_count": 0,
        "comment_count": 0,
        "hyperlink_count": 0,
        "external_link_count": 0,
        "row_layout_count": 0,
        "column_layout_count": 0,
        "drawing_object_count": 0,
        "image_count": 0,
        "chart_count": 0,
        "formula_reference_count": 0,
        "region_count": 0,
        "block_cell_link_count": 0,
        "caption_block_count": 0,
        "unassigned_cell_count": 0,
        "row_profile_count": 0,
        "column_profile_count": 0,
        "canonical_fact_count": 0,
    }

    defined_name_rows = _extract_defined_name_rows(wb_formulas, file_path, file_name) if wb_formulas is not None else []
    snapshot_counts["defined_name_count"] = len(defined_name_rows)
    if defined_name_rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO workbook_defined_names (
                file_path, file_name, defined_name, scope_sheet,
                refers_to, destinations_json, is_hidden, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            defined_name_rows,
        )

    external_link_rows = _extract_external_link_rows(wb_formulas, file_path, file_name) if wb_formulas is not None else []
    snapshot_counts["external_link_count"] = len(external_link_rows)
    if external_link_rows:
        conn.executemany(
            """
            INSERT OR REPLACE INTO workbook_external_links (
                file_path, file_name, link_index, target, relationship_id, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            external_link_rows,
        )

    now = datetime.now().isoformat()

    for sheet_index, sheet_name in enumerate(sheet_names, start=1):
        plan = formula_capture_plans.get(sheet_name)
        if plan is None:
            plan = (
                {"mode": "full"}
                if wb_formulas is not None
                else {"mode": "none", "reason_de": "Formeln wurden nicht geladen."}
            )
        plan_mode = str(plan.get("mode") or "none")
        plan_formula_map: dict[str, str] = plan.get("formulas") or {}
        ws = wb_formulas[sheet_name] if wb_formulas is not None and plan_mode == "full" else None
        # Full value load by default; with a configured cap read cap+1 rows so
        # an oversized sheet is detected without materializing all of it.
        probe_nrows = schema_row_cap + 1 if schema_row_cap is not None else None
        values_df = pd.read_excel(
            values_load_path, sheet_name=sheet_name, nrows=probe_nrows, engine="calamine", header=None
        )
        if schema_row_cap is not None and int(values_df.shape[0] or 0) > schema_row_cap:
            reason_de = (
                f"Blatt hat mehr als {schema_row_cap} Zeilen und wurde wegen des "
                f"konfigurierten Zeilenlimits nicht eingelesen. Es gibt keine "
                f"Teildaten: Fragen zu diesem Blatt werden abgelehnt, bis das "
                f"Limit erhoeht oder entfernt und die Datei erneut importiert wird."
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO sheet_ingest_status (
                    file_path, file_name, sheet_name, status, reason_de,
                    row_count_seen, row_cap, ingested_at
                ) VALUES (?, ?, ?, 'INCOMPLETE', ?, ?, ?, ?)
                """,
                (file_path, file_name, sheet_name, reason_de, int(values_df.shape[0] or 0), schema_row_cap, now),
            )
            incomplete_sheets[sheet_name] = reason_de
            conn.execute(
                """
                INSERT OR REPLACE INTO sheet_formula_status (
                    file_path, file_name, sheet_name, status, reason_de,
                    formula_cell_count, rows_scanned, row_count_seen,
                    formula_row_cap, ingested_at
                ) VALUES (?, ?, ?, 'NOT_LOADED', ?, 0, 0, ?, ?, ?)
                """,
                (
                    file_path,
                    file_name,
                    sheet_name,
                    "Blatt wegen des Zeilenlimits nicht eingelesen (INCOMPLETE); Formeln wurden nicht erfasst.",
                    int(values_df.shape[0] or 0),
                    plan.get("row_cap"),
                    now,
                ),
            )
            logger.warning(
                "Zeilenlimit %s ueberschritten: Blatt '%s' wird als INCOMPLETE markiert, nichts eingelesen.",
                schema_row_cap,
                sheet_name,
            )
            continue
        conn.execute(
            """
            INSERT OR REPLACE INTO sheet_ingest_status (
                file_path, file_name, sheet_name, status, reason_de,
                row_count_seen, row_cap, ingested_at
            ) VALUES (?, ?, ?, 'COMPLETE', '', ?, ?, ?)
            """,
            (file_path, file_name, sheet_name, int(values_df.shape[0] or 0), schema_row_cap, now),
        )
        ws_formulas = ws
        is_readonly = ws is None or not hasattr(ws, "merged_cells")
        formulas = {}
        if plan_mode == "map":
            logger.info(
                "Formelerfassung fuer Blatt '%s': gestreamt, %s Formeln%s.",
                sheet_name,
                len(plan_formula_map),
                " bis zum Zeilenlimit" if plan.get("partial") else "",
            )
        elif plan_mode == "none":
            logger.info("Formelerfassung fuer Blatt '%s': NOT_LOADED.", sheet_name)
        if ws is not None and not is_readonly:
            merged_spans = _merged_spans(ws)
            hidden_rows = _hidden_row_indices(ws)
            hidden_columns = _hidden_column_indices(ws)
            table_rows = _extract_excel_table_rows(ws, file_path, file_name, sheet_name)
            row_layout_rows = _extract_row_layout_rows(ws, file_path, file_name, sheet_name)
            column_layout_rows = _extract_column_layout_rows(ws, file_path, file_name, sheet_name)
            drawing_object_rows = _extract_drawing_object_rows(ws, file_path, file_name, sheet_name)
        else:
            merged_spans = []
            hidden_rows = set()
            hidden_columns = set()
            table_rows = []
            row_layout_rows = []
            column_layout_rows = []
            drawing_object_rows = []

        merged_rows = [
            (
                file_path,
                file_name,
                sheet_name,
                span["range_ref"],
                span["min_row"],
                span["max_row"],
                span["min_column"],
                span["max_column"],
                ws_formulas.cell(span["min_row"], span["min_column"]).coordinate,
                _value_to_text(ws_formulas.cell(span["min_row"], span["min_column"]).value),
                now,
            )
            for span in merged_spans
        ]

        sheet_cells: list[dict] = []
        max_row = int(values_df.shape[0] or 0)
        max_column = int(values_df.shape[1] or 0)
        for row_count, row_values in enumerate(values_df.itertuples(index=False, name=None), start=1):
            if row_count % 500 == 0:
                logger.info(f"[SCHEMA] Blatt '{sheet_name}': {row_count} Zeilen verarbeitet...")
            for column_index, cached_value in enumerate(row_values, start=1):
                if pd.isna(cached_value):
                    cached_value = None
                row_index = row_count
                cell_ref = f"{get_column_letter(column_index)}{row_index}"
                formula_cell = None if ws_formulas is None else ws_formulas.cell(row_index, column_index)
                if formula_cell is not None:
                    raw_value = formula_cell.value
                    has_payload = _cell_has_payload(formula_cell, cached_value)
                else:
                    # Streamed capture (2.4): formulas come from the per-sheet
                    # map; a formula cell without cached value still counts.
                    raw_value = plan_formula_map.get(cell_ref, cached_value)
                    has_payload = (
                        cached_value is not None and str(cached_value).strip() != ""
                    ) or cell_ref in plan_formula_map
                if not has_payload:
                    continue

                comment_obj = getattr(formula_cell, "comment", None)
                hyperlink_obj = getattr(formula_cell, "hyperlink", None)
                font = getattr(formula_cell, "font", None)
                fill = getattr(formula_cell, "fill", None)
                alignment = getattr(formula_cell, "alignment", None)

                hyperlink_target = ""
                if hyperlink_obj is not None:
                    hyperlink_target = getattr(hyperlink_obj, "target", "") or getattr(hyperlink_obj, "location", "") or ""

                formula_text = ""
                if isinstance(raw_value, str) and raw_value.startswith("="):
                    formula_text = raw_value
                    formulas[cell_ref] = formula_text
                merged_range = _locate_merged_range(row_index, column_index, merged_spans)
                raw_value_text = _value_to_text(raw_value)
                cached_value_text = _value_to_text(cached_value)

                sheet_cells.append(
                    {
                        "file_path": file_path,
                        "file_name": file_name,
                        "sheet_name": sheet_name,
                        "cell_ref": cell_ref,
                        "row_index": row_index,
                        "column_index": column_index,
                        "raw_value_text": raw_value_text,
                        "raw_value_type": _value_type_label(raw_value),
                        "cached_value_text": cached_value_text,
                        "cached_value_type": _value_type_label(cached_value),
                        "formula_text": formula_text,
                        "normalized_number": _coerce_numeric_snapshot(cached_value if cached_value is not None else raw_value),
                        "number_format": getattr(formula_cell, "number_format", "") or "",
                        "style_id": int(getattr(formula_cell, "style_id", 0) or 0),
                        "is_date": 1 if bool(getattr(formula_cell, "is_date", False)) else 0,
                        "is_merged": 1 if bool(merged_range) else 0,
                        "merged_range": merged_range,
                        "comment_text": getattr(comment_obj, "text", "") if comment_obj else "",
                        "hyperlink_target": hyperlink_target,
                        "font_name": getattr(font, "name", "") or "",
                        "font_bold": 1 if bool(getattr(font, "b", False)) else 0,
                        "font_italic": 1 if bool(getattr(font, "i", False)) else 0,
                        "fill_color": _color_to_text(getattr(fill, "fgColor", None)),
                        "alignment_horizontal": getattr(alignment, "horizontal", "") or "",
                        "alignment_vertical": getattr(alignment, "vertical", "") or "",
                        "hidden_row": 1 if row_index in hidden_rows else 0,
                        "hidden_column": 1 if column_index in hidden_columns else 0,
                        "ingested_at": now,
                    }
                )

        # 2.4: capture formula cells outside the cached-value extent. Files
        # saved without recalculation carry no cached values for formula
        # cells; calamine then trims trailing formula-only rows/columns, so
        # the value loop above never visits them and the formulas would
        # vanish while the sheet claims COMPLETE.
        extra_formula_entries: dict[str, str] = {}
        if plan_mode == "map":
            captured_refs = {cell["cell_ref"] for cell in sheet_cells}
            extra_formula_entries = {
                map_ref: formula_string
                for map_ref, formula_string in plan_formula_map.items()
                if map_ref not in captured_refs
            }
        elif plan_mode == "full" and ws_formulas is not None and not is_readonly:
            ws_max_row = int(getattr(ws_formulas, "max_row", 0) or 0)
            ws_max_column = int(getattr(ws_formulas, "max_column", 0) or 0)
            beyond_slices = []
            if ws_max_row > max_row:
                beyond_slices.append(
                    ws_formulas.iter_rows(min_row=max_row + 1, max_row=ws_max_row)
                )
            if ws_max_column > max_column and max_row > 0:
                beyond_slices.append(
                    ws_formulas.iter_rows(
                        min_row=1, max_row=max_row, min_col=max_column + 1, max_col=ws_max_column
                    )
                )
            for row_slice in beyond_slices:
                for row_cells in row_slice:
                    for extra_cell in row_cells:
                        extra_value = getattr(extra_cell, "value", None)
                        if isinstance(extra_value, str) and extra_value.startswith("="):
                            extra_formula_entries[extra_cell.coordinate] = extra_value
        for extra_ref, extra_formula in extra_formula_entries.items():
            extra_letters, extra_row = coordinate_from_string(extra_ref)
            extra_column = column_index_from_string(extra_letters)
            extra_merged_range = _locate_merged_range(int(extra_row), int(extra_column), merged_spans)
            formulas[extra_ref] = extra_formula
            sheet_cells.append(
                {
                    "file_path": file_path,
                    "file_name": file_name,
                    "sheet_name": sheet_name,
                    "cell_ref": extra_ref,
                    "row_index": int(extra_row),
                    "column_index": int(extra_column),
                    "raw_value_text": _value_to_text(extra_formula),
                    "raw_value_type": _value_type_label(extra_formula),
                    "cached_value_text": _value_to_text(None),
                    "cached_value_type": _value_type_label(None),
                    "formula_text": extra_formula,
                    "normalized_number": _coerce_numeric_snapshot(extra_formula),
                    "number_format": "",
                    "style_id": 0,
                    "is_date": 0,
                    "is_merged": 1 if bool(extra_merged_range) else 0,
                    "merged_range": extra_merged_range,
                    "comment_text": "",
                    "hyperlink_target": "",
                    "font_name": "",
                    "font_bold": 0,
                    "font_italic": 0,
                    "fill_color": "",
                    "alignment_horizontal": "",
                    "alignment_vertical": "",
                    "hidden_row": 1 if int(extra_row) in hidden_rows else 0,
                    "hidden_column": 1 if int(extra_column) in hidden_columns else 0,
                    "ingested_at": now,
                }
            )
            max_row = max(max_row, int(extra_row))
            max_column = max(max_column, int(extra_column))
        if extra_formula_entries:
            logger.info(
                "Formelerfassung fuer Blatt '%s': %s Formelzellen ausserhalb des "
                "Wertebereichs ergaenzt.",
                sheet_name,
                len(extra_formula_entries),
            )

        # 2.4: persist the per-sheet formula capture outcome (first-class).
        if plan_mode == "none":
            formula_status = "NOT_LOADED"
            formula_reason_de = str(plan.get("reason_de") or "Formeln wurden nicht geladen.")
            formula_rows_scanned = 0
        elif plan_mode == "map" and plan.get("partial"):
            formula_status = "PARTIAL"
            formula_rows_scanned = int(plan.get("rows_scanned") or 0)
            formula_reason_de = (
                f"Formeln nur fuer die ersten {formula_rows_scanned} von {max_row} Zeilen "
                f"erfasst (Formel-Zeilenlimit {plan.get('row_cap')}). Formelabhaengige "
                f"Antworten koennen unvollstaendig sein. Fuer vollstaendige Erfassung das "
                f"Limit erhoehen und die Datei erneut importieren."
            )
        else:
            formula_status = "COMPLETE"
            formula_reason_de = ""
            formula_rows_scanned = max_row
        conn.execute(
            """
            INSERT OR REPLACE INTO sheet_formula_status (
                file_path, file_name, sheet_name, status, reason_de,
                formula_cell_count, rows_scanned, row_count_seen,
                formula_row_cap, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_path,
                file_name,
                sheet_name,
                formula_status,
                formula_reason_de,
                len(formulas),
                formula_rows_scanned,
                max_row,
                plan.get("row_cap") if plan_mode == "map" else None,
                now,
            ),
        )

        block_rows, block_cell_rows, region_rows = _infer_sheet_blocks(
            file_path,
            file_name,
            sheet_name,
            sheet_cells,
            merged_spans,
            ws_formulas,
        )
        row_profile_rows = _build_row_profile_rows(
            file_path,
            file_name,
            sheet_name,
            sheet_cells,
            hidden_rows,
        )
        column_profile_rows = _build_column_profile_rows(
            file_path,
            file_name,
            sheet_name,
            sheet_cells,
        )
        formula_reference_rows = _extract_formula_reference_rows(
            sheet_cells,
            file_path,
            file_name,
            sheet_name,
        )
        canonical_fact_rows = _derive_canonical_fact_rows(
            file_path,
            file_name,
            sheet_name,
            sheet_cells,
            block_rows,
            region_rows,
            confirmed_label_mappings=confirmed_label_mappings,
        )

        if sheet_cells:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_cells (
                    file_path, file_name, sheet_name, cell_ref, row_index, column_index,
                    raw_value_text, raw_value_type, cached_value_text, cached_value_type,
                    formula_text, normalized_number, number_format, style_id, is_date,
                    is_merged, merged_range, comment_text, hyperlink_target, font_name,
                    font_bold, font_italic, fill_color, alignment_horizontal,
                    alignment_vertical, hidden_row, hidden_column, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        cell["file_path"],
                        cell["file_name"],
                        cell["sheet_name"],
                        cell["cell_ref"],
                        cell["row_index"],
                        cell["column_index"],
                        cell["raw_value_text"],
                        cell["raw_value_type"],
                        cell["cached_value_text"],
                        cell["cached_value_type"],
                        cell["formula_text"],
                        cell["normalized_number"],
                        cell["number_format"],
                        cell["style_id"],
                        cell["is_date"],
                        cell["is_merged"],
                        cell["merged_range"],
                        cell["comment_text"],
                        cell["hyperlink_target"],
                        cell["font_name"],
                        cell["font_bold"],
                        cell["font_italic"],
                        cell["fill_color"],
                        cell["alignment_horizontal"],
                        cell["alignment_vertical"],
                        cell["hidden_row"],
                        cell["hidden_column"],
                        cell["ingested_at"],
                    )
                    for cell in sheet_cells
                ],
            )

        if merged_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_merged_ranges (
                    file_path, file_name, sheet_name, range_ref, min_row, max_row,
                    min_column, max_column, anchor_cell_ref, anchor_value_text, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                merged_rows,
            )

        if row_layout_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_row_layouts (
                    file_path, file_name, sheet_name, row_index, height, custom_height,
                    hidden, outline_level, collapsed, style_id, has_style, thick_top,
                    thick_bottom, custom_format, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row_layout_rows,
            )

        if row_profile_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_row_profiles (
                    file_path, file_name, sheet_name, row_index, non_empty_cell_count,
                    text_cell_count, numeric_cell_count, formula_cell_count, merged_cell_count,
                    bold_cell_count, hidden, dominant_value_kind, caption_candidate, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row_profile_rows,
            )

        if column_profile_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_column_profiles (
                    file_path, file_name, sheet_name, column_index, column_letter, non_empty_cell_count,
                    text_cell_count, numeric_cell_count, formula_cell_count, merged_cell_count,
                    dominant_value_kind, header_candidate, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                column_profile_rows,
            )

        if column_layout_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_column_layouts (
                    file_path, file_name, sheet_name, column_key, column_index, min_index,
                    max_index, width, custom_width, hidden, outline_level, collapsed,
                    style_id, has_style, best_fit, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                column_layout_rows,
            )

        if table_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_excel_tables (
                    file_path, file_name, sheet_name, table_name, display_name, ref,
                    table_style_name, header_row_count, totals_row_shown, totals_row_count,
                    ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                table_rows,
            )

        if drawing_object_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_drawing_objects (
                    file_path, file_name, sheet_name, object_id, object_type,
                    anchor_cell_ref, name, description, width, height, source_path, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                drawing_object_rows,
            )

        if formula_reference_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_formula_references (
                    file_path, file_name, sheet_name, source_cell_ref, reference_ordinal,
                    ref_text, target_sheet_name, target_ref, is_cross_sheet, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                formula_reference_rows,
            )

        if block_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_blocks (
                    file_path, file_name, sheet_name, block_id, anchor_cell_ref,
                    min_row, max_row, min_column, max_column, non_empty_cell_count,
                    caption_text, caption_cell_ref, caption_origin, block_kind,
                    row_span_count, column_span_count, formula_cell_count,
                    numeric_cell_count, text_cell_count, merged_cell_count,
                    dominant_value_kind, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                block_rows,
            )

        if region_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_regions (
                    file_path, file_name, sheet_name, region_id, source_block_id,
                    region_kind, anchor_cell_ref, min_row, max_row, min_column, max_column,
                    section_title, contains_period_labels, contains_header_labels,
                    numeric_density, text_density, formula_density, confidence, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                region_rows,
            )

        if block_cell_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_block_cells (
                    file_path, file_name, sheet_name, block_id, cell_ref,
                    row_index, column_index, relation_role, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                block_cell_rows,
            )

        if canonical_fact_rows:
            conn.executemany(
                """
                INSERT OR REPLACE INTO workbook_canonical_facts (
                    file_path, file_name, sheet_name, fact_id, region_id, block_id,
                    row_index, column_index, source_cell_ref, label_text, canonical_label,
                    label_normalized, label_cell_ref, header_text, header_cell_ref,
                    period_text, period_cell_ref, period_grain, period_key, year_hint, quarter_hint, section_title,
                    currency_hint, value_numeric, value_text, formula_text, total_kind, is_total,
                    is_formula, flagged, confidence, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                canonical_fact_rows,
            )

        formula_cell_count = sum(1 for cell in sheet_cells if cell["formula_text"])
        comment_count = sum(1 for cell in sheet_cells if cell["comment_text"])
        hyperlink_count = sum(1 for cell in sheet_cells if cell["hyperlink_target"])
        caption_cell_count = sum(1 for block_row in block_rows if block_row[10])
        caption_block_count = sum(1 for block_row in block_rows if block_row[10])
        block_cell_link_count = len(block_cell_rows)
        unassigned_cell_count = max(0, len(sheet_cells) - block_cell_link_count)
        image_count = sum(1 for row in drawing_object_rows if row[4] == "image")
        chart_count = sum(1 for row in drawing_object_rows if row[4] == "chart")
        region_count = len(region_rows)
        canonical_fact_count = len(canonical_fact_rows)

        conn.execute(
            """
            INSERT OR REPLACE INTO workbook_sheets (
                file_path, file_name, sheet_name, sheet_index, sheet_state, is_hidden,
                max_row, max_column, dimension_ref, freeze_panes, auto_filter_ref, tab_color,
                merged_range_count, excel_table_count, non_empty_cell_count, formula_cell_count,
                comment_count, hyperlink_count, hidden_row_count, hidden_column_count,
                caption_cell_count, explicit_row_layout_count, explicit_column_layout_count,
                drawing_object_count, image_count, chart_count, formula_reference_count,
                region_count,
                block_cell_link_count, caption_block_count, unassigned_cell_count,
                row_profile_count, column_profile_count, canonical_fact_count,
                ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_path,
                file_name,
                sheet_name,
                sheet_index,
                getattr(ws_formulas, "sheet_state", "visible") if ws_formulas is not None else "visible",
                1 if ws_formulas is not None and getattr(ws_formulas, "sheet_state", "visible") != "visible" else 0,
                max_row,
                max_column,
                ws_formulas.calculate_dimension() if ws_formulas is not None else (f"A1:{get_column_letter(max_column)}{max_row}" if max_row and max_column else ""),
                str(getattr(ws_formulas, "freeze_panes", None)) if ws_formulas is not None and getattr(ws_formulas, "freeze_panes", None) else "",
                getattr(getattr(ws_formulas, "auto_filter", None), "ref", "") or "",
                _sheet_tab_color(ws_formulas) if ws_formulas is not None else "",
                len(merged_rows),
                len(table_rows),
                len(sheet_cells),
                formula_cell_count,
                comment_count,
                hyperlink_count,
                len(hidden_rows),
                len(hidden_columns),
                caption_cell_count,
                len(row_layout_rows),
                len(column_layout_rows),
                len(drawing_object_rows),
                image_count,
                chart_count,
                len(formula_reference_rows),
                region_count,
                block_cell_link_count,
                caption_block_count,
                unassigned_cell_count,
                len(row_profile_rows),
                len(column_profile_rows),
                canonical_fact_count,
                now,
            ),
        )

        snapshot_counts["excel_table_count"] += len(table_rows)
        snapshot_counts["merged_range_count"] += len(merged_rows)
        snapshot_counts["block_count"] += len(block_rows)
        snapshot_counts["non_empty_cell_count"] += len(sheet_cells)
        snapshot_counts["formula_cell_count"] += formula_cell_count
        snapshot_counts["comment_count"] += comment_count
        snapshot_counts["hyperlink_count"] += hyperlink_count
        snapshot_counts["row_layout_count"] += len(row_layout_rows)
        snapshot_counts["column_layout_count"] += len(column_layout_rows)
        snapshot_counts["drawing_object_count"] += len(drawing_object_rows)
        snapshot_counts["image_count"] += image_count
        snapshot_counts["chart_count"] += chart_count
        snapshot_counts["formula_reference_count"] += len(formula_reference_rows)
        snapshot_counts["region_count"] += region_count
        snapshot_counts["block_cell_link_count"] += block_cell_link_count
        snapshot_counts["caption_block_count"] += caption_block_count
        snapshot_counts["unassigned_cell_count"] += unassigned_cell_count
        snapshot_counts["row_profile_count"] += len(row_profile_rows)
        snapshot_counts["column_profile_count"] += len(column_profile_rows)
        snapshot_counts["canonical_fact_count"] += canonical_fact_count

    workbook_title = getattr(getattr(wb_formulas, "properties", None), "title", "") or ""
    conn.execute(
        """
        INSERT OR REPLACE INTO workbook_files (
            file_path, file_name, file_hash, workbook_title, sheet_count,
            defined_name_count, excel_table_count, merged_range_count, block_count,
            non_empty_cell_count, formula_cell_count, comment_count, hyperlink_count,
            external_link_count, row_layout_count, column_layout_count,
            drawing_object_count, image_count, chart_count, formula_reference_count,
            region_count,
            block_cell_link_count, caption_block_count, unassigned_cell_count,
            row_profile_count, column_profile_count, canonical_fact_count,
            ingested_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_path,
            file_name,
            file_hash,
            workbook_title,
            snapshot_counts["sheet_count"],
            snapshot_counts["defined_name_count"],
            snapshot_counts["excel_table_count"],
            snapshot_counts["merged_range_count"],
            snapshot_counts["block_count"],
            snapshot_counts["non_empty_cell_count"],
            snapshot_counts["formula_cell_count"],
            snapshot_counts["comment_count"],
            snapshot_counts["hyperlink_count"],
            snapshot_counts["external_link_count"],
            snapshot_counts["row_layout_count"],
            snapshot_counts["column_layout_count"],
            snapshot_counts["drawing_object_count"],
            snapshot_counts["image_count"],
            snapshot_counts["chart_count"],
            snapshot_counts["formula_reference_count"],
            snapshot_counts["region_count"],
            snapshot_counts["block_cell_link_count"],
            snapshot_counts["caption_block_count"],
            snapshot_counts["unassigned_cell_count"],
            snapshot_counts["row_profile_count"],
            snapshot_counts["column_profile_count"],
            snapshot_counts["canonical_fact_count"],
            now,
        ),
    )
    conn.commit()
    try:
        _append_period_debug_sample(conn, file_path)
    except Exception as exc:
        logger.warning("Period debug export konnte nicht geschrieben werden: %s", exc)
    return snapshot_counts, incomplete_sheets


# ---------------------------------------------------------------------------
# Header detection
# ---------------------------------------------------------------------------

def _load_snapshot_sheet_cells(
    conn: sqlite3.Connection,
    file_path: str,
    sheet_name: str,
) -> list[dict]:
    """Load persisted snapshot cells for one sheet."""
    cursor = conn.execute(
        """
        SELECT
            row_index,
            column_index,
            raw_value_text,
            cached_value_text,
            cached_value_type,
            normalized_number,
            is_date,
            merged_range
        FROM workbook_cells
        WHERE file_path = ? AND sheet_name = ?
        ORDER BY row_index, column_index
        """,
        (file_path, sheet_name),
    )
    columns = [desc[0] for desc in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _snapshot_cell_materialized_value(cell: dict) -> Any:
    """Materialize one snapshot cell value for downstream DataFrame reconstruction."""
    normalized_number = cell.get("normalized_number")
    if normalized_number is not None:
        return normalized_number
    cached_value_text = str(cell.get("cached_value_text", "") or "")
    raw_value_text = str(cell.get("raw_value_text", "") or "")
    value_text = cached_value_text if cached_value_text.strip() else raw_value_text
    return value_text if value_text.strip() else None


def _build_snapshot_header_values(
    sheet_cells: list[dict],
    header_excel_row: int,
    max_column: int,
) -> list[Any]:
    """Rebuild header values from snapshot cells, expanding merged header anchors."""
    header_cells = [
        cell for cell in sheet_cells
        if int(cell.get("row_index", 0) or 0) == header_excel_row
    ]
    direct_values = {
        int(cell["column_index"]): _snapshot_cell_materialized_value(cell)
        for cell in header_cells
    }
    merged_values: dict[int, Any] = {}

    for cell in header_cells:
        merged_range = str(cell.get("merged_range", "") or "").strip()
        value = _snapshot_cell_materialized_value(cell)
        if not merged_range or value in (None, ""):
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(merged_range)
        except Exception:
            continue
        if not (min_row <= header_excel_row <= max_row):
            continue
        for column_index in range(min_col, max_col + 1):
            merged_values.setdefault(column_index, value)

    return [
        direct_values.get(column_index)
        if direct_values.get(column_index) not in (None, "")
        else merged_values.get(column_index, "")
        for column_index in range(1, max_column + 1)
    ]


def detect_header_row(sheet_cells: list[dict]) -> tuple[int, list[str]]:
    """
    Scan first HEADER_SCAN_ROWS rows.  The row with the highest density of
    header-like text cells is the header row.

    Returns (header_row_index (0-based), list_of_header_values).
    """
    if not sheet_cells:
        return 0, []

    max_row = max(int(cell["row_index"]) for cell in sheet_cells)
    max_column = max(int(cell["column_index"]) for cell in sheet_cells)
    cell_lookup = {
        (int(cell["row_index"]), int(cell["column_index"])): _snapshot_cell_materialized_value(cell)
        for cell in sheet_cells
    }

    best_row_idx = 0
    best_score = (-1.0, -1.0, -1, -1)
    best_values: list[str] = []

    for row_idx in range(1, min(max_row or 1, HEADER_SCAN_ROWS) + 1):
        values = []
        header_like_count = 0
        text_cell_count = 0
        non_empty_count = 0
        for column_index in range(1, max_column + 1):
            val = cell_lookup.get((row_idx, column_index))
            if val is not None and str(val).strip():
                text = str(val).strip()
                non_empty_count += 1
                if isinstance(val, str):
                    text_cell_count += 1
                    # Prefer labels/header text over numeric-looking strings.
                    if re.search(r"[A-Za-zÃ„Ã–ÃœÃ¤Ã¶Ã¼ÃŸ]", text):
                        header_like_count += 1
                values.append(text)
            else:
                values.append("")
        if non_empty_count == 0:
            score = (0.0, 0.0, 0, 0)
        else:
            score = (
                header_like_count / non_empty_count,
                text_cell_count / non_empty_count,
                header_like_count,
                text_cell_count,
            )
        if score > best_score:
            best_score = score
            best_row_idx = row_idx
            best_values = values

    # Remove trailing empty columns
    while best_values and not best_values[-1]:
        best_values.pop()

    return best_row_idx - 1, best_values  # 0-based index


# ---------------------------------------------------------------------------
# Pivot table detection
# ---------------------------------------------------------------------------

def has_pivot_tables(ws: openpyxl.worksheet.worksheet.Worksheet) -> bool:
    """Check if sheet contains pivot tables."""
    try:
        return bool(ws._pivots)
    except AttributeError:
        return False


# ---------------------------------------------------------------------------
# Merged cell handling
# ---------------------------------------------------------------------------

def get_merged_ranges(ws: openpyxl.worksheet.worksheet.Worksheet) -> list[str]:
    """Return list of merged cell range strings, log warnings."""
    merged_cells = getattr(ws, "merged_cells", None)
    if merged_cells is None:
        return []
    merged = []
    for merge_range in merged_cells.ranges:
        range_str = str(merge_range)
        merged.append(range_str)
        logger.warning(f"ZusammengefÃ¼hrte Zellen erkannt: {range_str} in Blatt '{ws.title}'")
    return merged


# ---------------------------------------------------------------------------
# Data type inference
# ---------------------------------------------------------------------------

def infer_column_types(df: pd.DataFrame) -> dict[str, str]:
    """Infer a simple type label for each column based on pandas dtype + values."""
    type_map = {}
    for col in df.columns:
        dtype = str(df[col].dtype)
        if "int" in dtype:
            type_map[str(col)] = "Ganzzahl"
        elif "float" in dtype:
            type_map[str(col)] = "Dezimalzahl"
        elif "datetime" in dtype:
            type_map[str(col)] = "Datum"
        elif "bool" in dtype:
            type_map[str(col)] = "Wahrheitswert"
        else:
            # Check if string column contains mostly numbers
            non_null = df[col].dropna()
            if len(non_null) > 0:
                numeric_count = sum(1 for v in non_null if _looks_numeric(v))
                if numeric_count / len(non_null) > 0.7:
                    type_map[str(col)] = "Zahl (als Text)"
                else:
                    type_map[str(col)] = "Text"
            else:
                type_map[str(col)] = "Leer"
    return type_map


def _looks_numeric(val: Any) -> bool:
    """Check if a value looks numeric."""
    try:
        float(str(val).replace(",", ".").replace(" ", "").replace("â‚¬", "").replace("%", ""))
        return True
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# German number format normalization
# ---------------------------------------------------------------------------

# Pattern: 1.234,56 or 1.234.567,89 â€” period-as-thousands, comma-as-decimal
_GERMAN_FULL_RE = re.compile(r"^-?\d{1,3}(\.\d{3})+(,\d+)?$")

# Pattern: 12,5 or 0,75 or 123,456 â€” comma-as-decimal only, no thousands separator
_GERMAN_DECIMAL_RE = re.compile(r"^-?\d+(,\d+)$")


def normalize_german_number(value: Any) -> Any:
    """
    Normalize a single cell value from German number format to Python numeric.

    Rules:
        1. Already int/float â†’ pass through.
        2. String matching full German format (1.234,56) â†’ strip dots, commaâ†’dot, float.
        3. String matching simple German decimal (12,5) â†’ commaâ†’dot, float.
           Only if it looks purely numeric â€” "Ja, nein" stays a string.
        4. All other values â†’ pass through unchanged.
        5. Conversion errors â†’ pass through original, log debug warning.
    """
    # Rule 1: already numeric
    if isinstance(value, (int, float)):
        return value

    # Not a string â†’ pass through (None, datetime, bool, etc.)
    if not isinstance(value, str):
        return value

    s = value.strip()
    if not s:
        return value

    # Rule 2: full German format with thousands separators  e.g. 1.234,56
    if _GERMAN_FULL_RE.match(s):
        try:
            converted = s.replace(".", "").replace(",", ".")
            return float(converted)
        except (ValueError, OverflowError) as e:
            logger.debug(f"German number conversion failed for '{s}': {e}")
            return value

    # Rule 3: simple German decimal  e.g. 12,5
    if _GERMAN_DECIMAL_RE.match(s):
        try:
            converted = s.replace(",", ".")
            return float(converted)
        except (ValueError, OverflowError) as e:
            logger.debug(f"German decimal conversion failed for '{s}': {e}")
            return value

    # Rule 4: simple English decimal fallback e.g. 12.5
    if re.fullmatch(r"-?\d+\.\d+", s):
        try:
            logger.debug(f"English decimal fallback triggered for '{s}'")
            return float(s)
        except (ValueError, OverflowError) as e:
            logger.debug(f"English decimal conversion failed for '{s}': {e}")
            return value

    # Rule 5: everything else passes through unchanged
    return value


# ---------------------------------------------------------------------------
# Ollama calls
# ---------------------------------------------------------------------------

def ollama_available() -> bool:
    """Check if Ollama is reachable."""
    try:
        resp = requests.get(f"{get_ollama_url()}/api/tags", timeout=5)
        return resp.status_code == 200
    except Exception:
        return False


def get_semantic_descriptions(headers: list[str]) -> dict[str, str]:
    """
    Call local Ollama to get plain-German descriptions for column headers.
    Returns dict {header: description}.
    Falls back to raw headers if Ollama is unavailable.
    """
    if not headers:
        return {}

    # Filter out empty headers
    clean_headers = [h for h in headers if h.strip()]
    if not clean_headers:
        return {}

    if len(clean_headers) > OLLAMA_HEADER_SKIP_THRESHOLD:
        logger.info(
            f"Spaltenanzahl {len(clean_headers)} > {OLLAMA_HEADER_SKIP_THRESHOLD} "
            "— Ollama-Beschreibung wird übersprungen, Rohüberschriften werden verwendet."
        )
        return {h: h for h in clean_headers}

    sent_headers = clean_headers[:OLLAMA_HEADER_BATCH_LIMIT]
    truncated = len(sent_headers) < len(clean_headers)
    if truncated:
        logger.info(
            f"Ollama-Beschreibung wird auf {OLLAMA_HEADER_BATCH_LIMIT} Spalten begrenzt "
            f"(gesamt: {len(clean_headers)})."
        )

    system_prompt = (
        "Du bist ein Datenanalyst fuer deutsche Steuerberater. Du bekommst "
        "eine Liste von SpaltenÃ¼berschriften aus einer Excel-Tabelle. "
        "Beschreibe jede Ãœberschrift auf Deutsch in einem kurzen Satz. "
        "Antworte nur mit einem JSON-Objekt, keine Erklaerungen, "
        "keine Markdown-Formatierung."
    )

    user_message = json.dumps(sent_headers, ensure_ascii=False)

    num_ctx = get_num_ctx()
    try:
        resp = requests.post(
                f"{get_ollama_url()}/api/generate",
            json={
                "model": get_ollama_model(),
                "prompt": user_message,
                "system": system_prompt,
                "stream": False,
                "options": {"temperature": 0.0, "num_ctx": num_ctx},
                **think_field(),
            },
            timeout=OLLAMA_REQUEST_TIMEOUT_SECS,
        )
        resp.raise_for_status()
        body = resp.json()
        assert_prompt_fit(body, num_ctx, "snapshot.describe_headers")
        raw_text = body.get("response", "")

        # Try to parse JSON from response â€” sometimes LLM wraps in backticks
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)

        descriptions = json.loads(cleaned)

        # Ensure it's a dict
        if isinstance(descriptions, dict):
            result = {header: str(descriptions.get(header, header)) for header in sent_headers}
        elif isinstance(descriptions, list):
            # If LLM returned a list, zip with headers
            result = {
                header: str(description)
                for header, description in zip(sent_headers, descriptions)
            }
        else:
            logger.warning("Ollama-Antwort ist kein gÃ¼ltiges JSON-Objekt â€” RohÃ¼berschriften werden verwendet.")
            return {h: h for h in clean_headers}

        for header in clean_headers:
            result.setdefault(header, header)
        return result

    except requests.exceptions.Timeout:
        logger.warning("Ollama-Zeitueberschreitung - Rohueberschriften werden verwendet.")
        return {h: h for h in clean_headers}
    except requests.exceptions.ConnectionError:
        logger.warning("Ollama nicht erreichbar â€” semantische Beschreibungen werden Ã¼bersprungen.")
        return {h: h for h in clean_headers}
    except (json.JSONDecodeError, KeyError) as e:
        logger.warning(f"Ollama-Antwort konnte nicht geparst werden: {e} â€” RohÃ¼berschriften werden verwendet.")
        return {h: h for h in clean_headers}
    except Exception as e:
        logger.warning(f"Ollama-Fehler: {e} â€” RohÃ¼berschriften werden verwendet.")
        return {h: h for h in clean_headers}


# ---------------------------------------------------------------------------
# Sheet data extraction
# ---------------------------------------------------------------------------

def extract_sheet_data(
    sheet_cells: list[dict],
    header_row_idx: int,
) -> tuple[pd.DataFrame, list[int]]:
    """
    Rebuild a sheet DataFrame from persisted snapshot records.
    header_row_idx is 0-based.

    Returns (df, source_rows): source_rows holds the real 1-based Excel row
    for every DataFrame row. Blank rows are skipped in the DataFrame, so row
    positions and Excel rows diverge - source_rows is the persisted truth
    that citation code must use instead of positional arithmetic (2.3).
    """
    if not sheet_cells:
        return pd.DataFrame(), []

    header_excel_row = header_row_idx + 1
    row_buckets: dict[int, dict[int, Any]] = {}
    max_column = 0
    for cell in sheet_cells:
        row_index = int(cell["row_index"])
        column_index = int(cell["column_index"])
        row_buckets.setdefault(row_index, {})[column_index] = _snapshot_cell_materialized_value(cell)
        max_column = max(max_column, column_index)

    if max_column <= 0:
        return pd.DataFrame(), []

    raw_headers = _build_snapshot_header_values(
        sheet_cells,
        header_excel_row,
        max_column,
    )
    headers = normalize_headers(raw_headers)

    rows: list[list[Any]] = []
    source_rows: list[int] = []
    for row_index in sorted(row_buckets):
        if row_index <= header_excel_row:
            continue
        row_values = [
            row_buckets[row_index].get(column_index)
            for column_index in range(1, max_column + 1)
        ]
        if not any(value is not None and str(value).strip() for value in row_values):
            continue
        rows.append(row_values)
        source_rows.append(row_index)

    return pd.DataFrame(rows, columns=headers), source_rows


# ---------------------------------------------------------------------------
# SQLite data table creation
# ---------------------------------------------------------------------------

# Engine-internal column carrying the real 1-based Excel row per captured row
# (2.3). Never listed in schema_fingerprints headers, so the SQL LLM and the
# deterministic rebuilds (which only match columns named in the question)
# cannot select it as a metric.
SOURCE_ROW_COLUMN = "__source_row"


def create_data_table(
    conn: sqlite3.Connection,
    table_name: str,
    df: pd.DataFrame,
    source_rows: list[int] | None = None,
) -> None:
    """Create a SQLite table from a DataFrame. Overwrites if exists.
    Applies German number normalization to all cells before writing.
    source_rows persists the real 1-based Excel row per captured row (2.3)."""
    conn.execute(f'DROP TABLE IF EXISTS "{table_name}";')
    # Normalize German numbers in every cell before writing to SQLite
    df_normalized = df.map(normalize_german_number)
    if source_rows is not None:
        if len(source_rows) != len(df_normalized):
            raise ValueError(
                f"source_rows ({len(source_rows)}) passt nicht zur Zeilenzahl ({len(df_normalized)})"
            )
        df_normalized[SOURCE_ROW_COLUMN] = [int(row_index) for row_index in source_rows]
    df_normalized.to_sql(table_name, conn, if_exists="replace", index=False)
    conn.commit()
    logger.info(f"SQLite-Tabelle erstellt: '{table_name}' ({len(df)} Zeilen, {len(df.columns)} Spalten)")


def replace_sheet_column_map(
    conn: sqlite3.Connection,
    file_path: str,
    file_name: str,
    sheet_name: str,
    column_names: list[str],
    header_row_idx: int,
) -> None:
    """Persist the real Excel coordinate of every data-table column (2.3).

    Position p (0-based) in the rebuilt DataFrame corresponds to Excel column
    p+1 by construction: extract_sheet_data materializes columns 1..max_column
    in order and normalize_headers never drops or reorders entries.
    header_row_idx is 0-based like in schema_fingerprints.
    """
    header_row = int(header_row_idx) + 1
    conn.execute(
        "DELETE FROM sheet_column_map WHERE file_path = ? AND sheet_name = ?",
        (file_path, sheet_name),
    )
    ingested_at = datetime.now().isoformat()
    for position, column_name in enumerate(column_names):
        column_index = position + 1
        column_letter = get_column_letter(column_index)
        conn.execute(
            """
            INSERT OR REPLACE INTO sheet_column_map
            (file_path, file_name, sheet_name, column_name, column_index,
             column_letter, header_cell_ref, header_row, ingested_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_path,
                file_name,
                sheet_name,
                str(column_name),
                column_index,
                column_letter,
                f"{column_letter}{header_row}",
                header_row,
                ingested_at,
            ),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# ChromaDB chunking and population
# ---------------------------------------------------------------------------

def get_chroma_client() -> Any:
    """Return a persistent ChromaDB client."""
    import chromadb

    return chromadb.PersistentClient(path=str(get_chroma_persist_dir()))


def delete_chunks_for_file(
    collection: Any | None,
    file_path: str,
    file_name: str,
) -> None:
    """Delete all existing chunks for a file path, with basename fallback for legacy metadata."""
    if collection is None:
        return
    deleted_ids: set[str] = set()
    filters = []
    if file_path:
        filters.append({"file_path": file_path})
    if file_name:
        filters.append({"file_name": file_name})

    try:
        for where in filters:
            existing = collection.get(where=where)
            ids = [
                chunk_id
                for chunk_id in (existing.get("ids") or [])
                if chunk_id not in deleted_ids
            ]
            if ids:
                collection.delete(ids=ids)
                deleted_ids.update(ids)

        if deleted_ids:
            logger.info(f"ChromaDB: {len(deleted_ids)} alte Chunks fÃ¼r '{file_name}' gelÃ¶scht.")
    except Exception as e:
        logger.warning(f"ChromaDB LÃ¶schfehler: {e}")


def _estimate_tokens(text: str) -> int:
    """Rough token estimate â€” ~1 token per 4 chars for German text."""
    return len(text) // 4


def chunk_data_sheet(
    df: pd.DataFrame,
    file_path: str,
    file_name: str,
    sheet_name: str,
    headers: list[str],
    semantic_desc: dict[str, str],
    has_pivot: bool,
) -> list[dict]:
    """
    Chunk a data sheet into groups of CHUNK_ROW_GROUP_SIZE rows.
    Each chunk starts with headers repeated for context.
    Returns list of {id, text, metadata} dicts.
    """
    chunks = []
    total_rows = len(df)
    file_token = _file_table_prefix(file_name, file_path)

    if total_rows == 0:
        return chunks

    # Build header context line
    header_line = "Spalten: " + " | ".join(headers)

    for start_idx in range(0, total_rows, CHUNK_ROW_GROUP_SIZE):
        end_idx = min(start_idx + CHUNK_ROW_GROUP_SIZE, total_rows)
        row_slice = df.iloc[start_idx:end_idx]

        # Build chunk text: header + each row as "ColName: Value" pairs
        lines = [header_line, ""]
        for _, row in row_slice.iterrows():
            row_parts = []
            for col in df.columns:
                val = row[col]
                if pd.notna(val):
                    row_parts.append(f"{col}: {val}")
            if row_parts:
                lines.append(" | ".join(row_parts))

        chunk_text = "\n".join(lines)

        # Trim if too long (soft limit)
        if _estimate_tokens(chunk_text) > MAX_CHUNK_TOKENS_APPROX * 1.5:
            # Truncate to roughly MAX_CHUNK_TOKENS_APPROX * 4 chars
            chunk_text = chunk_text[: MAX_CHUNK_TOKENS_APPROX * 4] + "\n[...]"

        chunk_id = f"{file_token}__{sheet_name}__rows_{start_idx + 1}_to_{end_idx}"
        chunk_id = re.sub(r"[^a-zA-Z0-9_]", "_", chunk_id)

        metadata = {
            "file_path": file_path,
            "file_name": file_name,
            "sheet_name": sheet_name,
            "row_range": f"rows {start_idx + 1}-{end_idx}",
            "column_names": json.dumps(headers, ensure_ascii=False),
            "has_pivot_table": has_pivot,
        }

        chunks.append({
            "id": chunk_id,
            "text": chunk_text,
            "metadata": metadata,
        })

    return chunks


def chunk_summary_sheet(
    df: pd.DataFrame,
    file_path: str,
    file_name: str,
    sheet_name: str,
    headers: list[str],
    has_pivot: bool,
) -> list[dict]:
    """
    Chunk a summary/pivot sheet by detecting labeled sections.
    A section starts with a non-empty cell in column A followed by
    data rows. Falls back to row-group chunking if no sections detected.
    """
    chunks = []
    current_section_label = None
    current_section_lines: list[str] = []
    chunk_counter = 0
    file_token = _file_table_prefix(file_name, file_path)

    for row in df.itertuples(index=False, name=None):
        values = list(row)
        non_empty = [v for v in values if v is not None and str(v).strip()]

        if not non_empty:
            # Empty row â€” might be section separator
            if current_section_lines:
                # Flush current section as chunk
                chunk_counter += 1
                chunk_text = f"Abschnitt: {current_section_label or 'Ohne Bezeichnung'}\n"
                chunk_text += "\n".join(current_section_lines)
                chunk_id = f"{file_token}__{sheet_name}__section_{chunk_counter}"
                chunk_id = re.sub(r"[^a-zA-Z0-9_]", "_", chunk_id)

                chunks.append({
                    "id": chunk_id,
                    "text": chunk_text,
                    "metadata": {
                        "file_path": file_path,
                        "file_name": file_name,
                        "sheet_name": sheet_name,
                        "section_label": current_section_label or "Ohne Bezeichnung",
                        "column_names": json.dumps(headers, ensure_ascii=False),
                        "has_pivot_table": has_pivot,
                    },
                })
                current_section_label = None
                current_section_lines = []
            continue

        # Check if this looks like a section header (bold text in col A, few other values)
        first_val = values[0]
        if first_val is not None and len(non_empty) <= 2 and isinstance(first_val, str):
            # Likely a section label
            if current_section_lines:
                # Flush previous section
                chunk_counter += 1
                chunk_text = f"Abschnitt: {current_section_label or 'Ohne Bezeichnung'}\n"
                chunk_text += "\n".join(current_section_lines)
                chunk_id = f"{file_token}__{sheet_name}__section_{chunk_counter}"
                chunk_id = re.sub(r"[^a-zA-Z0-9_]", "_", chunk_id)
                chunks.append({
                    "id": chunk_id,
                    "text": chunk_text,
                    "metadata": {
                        "file_path": file_path,
                        "file_name": file_name,
                        "sheet_name": sheet_name,
                        "section_label": current_section_label or "Ohne Bezeichnung",
                        "column_names": json.dumps(headers, ensure_ascii=False),
                        "has_pivot_table": has_pivot,
                    },
                })
                current_section_lines = []

            current_section_label = str(first_val).strip()
        else:
            # Data row â€” add to current section
            parts = [f"{str(v).strip()}" for v in values if v is not None and str(v).strip()]
            current_section_lines.append(" | ".join(parts))

    # Flush last section
    if current_section_lines:
        chunk_counter += 1
        chunk_text = f"Abschnitt: {current_section_label or 'Ohne Bezeichnung'}\n"
        chunk_text += "\n".join(current_section_lines)
        chunk_id = f"{file_token}__{sheet_name}__section_{chunk_counter}"
        chunk_id = re.sub(r"[^a-zA-Z0-9_]", "_", chunk_id)
        chunks.append({
            "id": chunk_id,
            "text": chunk_text,
            "metadata": {
                "file_path": file_path,
                "file_name": file_name,
                "sheet_name": sheet_name,
                "section_label": current_section_label or "Ohne Bezeichnung",
                "column_names": json.dumps(headers, ensure_ascii=False),
                "has_pivot_table": has_pivot,
            },
        })

    return chunks


def populate_chromadb(chunks: list[dict], collection: Any | None, chroma_available: bool) -> int:
    """Add chunks to ChromaDB collection. Returns count added."""
    if not chunks:
        return 0
    if not chroma_available or collection is None:
        logger.warning("ChromaDB ist nicht verfuegbar - Schema-Embedding wird uebersprungen.")
        return 0

    ids = [c["id"] for c in chunks]
    documents = [c["text"] for c in chunks]
    metadatas = [c["metadata"] for c in chunks]
    embeddings = []
    for i in range(0, len(documents), EMBEDDING_BATCH_SIZE):
        embeddings.extend(embed_texts_locally(documents[i : i + EMBEDDING_BATCH_SIZE]))

    # ChromaDB batch limit is 5461 â€” split if needed
    batch_size = 5000
    total_added = 0
    for i in range(0, len(ids), batch_size):
        batch_ids = ids[i : i + batch_size]
        batch_docs = documents[i : i + batch_size]
        batch_meta = metadatas[i : i + batch_size]
        batch_embeddings = embeddings[i : i + batch_size]
        if chroma_available:
            collection.add(
                ids=batch_ids,
                documents=batch_docs,
                metadatas=batch_meta,
                embeddings=batch_embeddings,
            )
            total_added += len(batch_ids)

    return total_added


# ---------------------------------------------------------------------------
# Re-ingestion cleanup
# ---------------------------------------------------------------------------

def cleanup_existing_file(conn: sqlite3.Connection, file_path: str, file_name: str, collection: Any | None) -> None:
    """Delete all existing data for a file (explicit destructive deletion).

    Since trust repair 2.2, discover_schema no longer calls this before
    ingesting - activate_staged_ingest swaps old->new atomically instead.
    Kept for explicit file deletion flows and older callers.
    """
    # 1. Get existing sheet names for this file to drop data tables
    cursor = conn.execute(
        "SELECT sheet_name FROM schema_fingerprints WHERE file_path = ?",
        (file_path,),
    )
    existing_sheets = [row[0] for row in cursor.fetchall()]

    _drop_data_tables_for_sheets(conn, file_name, file_path, existing_sheets)

    # 2. Delete schema fingerprint + entity + raw snapshot rows
    _delete_file_scoped_rows(conn, file_path)
    conn.commit()

    # 3. Delete ChromaDB chunks
    delete_chunks_for_file(collection, file_path, file_name)

    if existing_sheets:
        logger.info(f"Vorhandene Daten fÃ¼r '{file_name}' gelÃ¶scht â€” Neuaufnahme wird durchgefÃ¼hrt.")


# ---------------------------------------------------------------------------
# Legacy .xls compatibility
# ---------------------------------------------------------------------------

def _convert_legacy_xls_to_xlsx(file_path: str) -> str:
    """Convert a legacy .xls workbook to a temporary .xlsx file for normal ingestion."""
    workbook = None
    temp_output_path: Optional[Path] = None
    try:
        try:
            workbook = pd.ExcelFile(file_path, engine="xlrd")
        except ImportError as exc:
            raise RuntimeError(
                "Fuer den Import von Legacy-.xls-Dateien wird das lokale Paket 'xlrd' benoetigt."
            ) from exc

        temp_handle = tempfile.NamedTemporaryFile(prefix="localki_xls_", suffix=".xlsx", delete=False)
        temp_handle.close()
        temp_output_path = Path(temp_handle.name)

        with pd.ExcelWriter(temp_output_path, engine="openpyxl") as writer:
            for sheet_name in workbook.sheet_names:
                df = workbook.parse(sheet_name=sheet_name, header=None, dtype=object)
                df.to_excel(writer, sheet_name=sheet_name, index=False, header=False)

        return str(temp_output_path)
    except Exception as exc:
        if temp_output_path is not None:
            temp_output_path.unlink(missing_ok=True)
        raise RuntimeError(f"Legacy-.xls konnte nicht nach .xlsx konvertiert werden: {exc}") from exc
    finally:
        if workbook is not None:
            workbook.close()


# ---------------------------------------------------------------------------
# Stage-then-swap re-ingestion (trust repair 2.2)
#
# A re-ingest never touches the live tables until the new version is fully
# parsed. The whole ingest runs against a separate STAGING database
# (<engine_db>.staging.v<version_id>.db, tracked in ingest_versions); the
# old->new swap happens in one SQLite transaction on the live database, so a
# killed or failed ingest leaves the previous version untouched and answering.
# ---------------------------------------------------------------------------

# Exit code used by the test-only fault injection (LOCALKI_INGEST_FAULT).
FAULT_EXIT_CODE = 86
# Orphaned STAGING versions older than this are swept by cleanup_staged_ingests.
STAGING_ABANDON_AGE_SECONDS = 3600

# Staging connections currently open in this process, keyed by version_id,
# so the failure path can close them before removing the staging file.
_OPEN_STAGING_CONNECTIONS: dict[int, sqlite3.Connection] = {}

# Every live table that stores per-file rows (all keyed by file_path). Must
# stay in sync with the DDLs above; used for the delete+copy in the swap and
# for cleanup_existing_file.
_FILE_SCOPED_TABLES = (
    "schema_fingerprints",
    "sheet_entities",
    "file_index",
    "workbook_blocks",
    "workbook_regions",
    "workbook_canonical_facts",
    "workbook_block_cells",
    "workbook_cells",
    "workbook_excel_tables",
    "workbook_defined_names",
    "workbook_external_links",
    "workbook_formula_references",
    "workbook_drawing_objects",
    "workbook_column_profiles",
    "workbook_column_layouts",
    "workbook_row_profiles",
    "workbook_row_layouts",
    "workbook_merged_ranges",
    "workbook_sheets",
    "workbook_files",
    "sheet_ingest_status",
    "sheet_column_map",
    "sheet_formula_status",
)

# Surrogate autoincrement ids are never copied between databases; fresh ids
# are assigned on activation while ORDER BY keeps the per-file row order.
_AUTOID_COLUMNS = {
    "schema_fingerprints": "id",
    "sheet_entities": "id",
}


def _fault_injection_point(name: str) -> None:
    """Test-only crash hook: LOCALKI_INGEST_FAULT=<name> kills the process here.

    os._exit skips all Python-level cleanup, simulating a hard kill for the
    stage-then-swap acceptance test. No-op unless the env var matches.
    """
    if os.environ.get("LOCALKI_INGEST_FAULT") == name:
        logger.warning("Fault-Injection aktiv (%s) - Prozess wird hart beendet.", name)
        os._exit(FAULT_EXIT_CODE)


def _unlink_sqlite_files(db_file_path: str) -> int:
    """Remove a SQLite database file plus its -wal/-shm sidecars (best effort)."""
    removed = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(db_file_path + suffix)
        try:
            if candidate.exists():
                candidate.unlink()
                removed += 1
        except OSError as exc:
            logger.warning("Staging-Datei konnte nicht entfernt werden: %s (%s)", candidate, exc)
    return removed


def _data_table_name_variants(file_name: str, sheet_name: str, file_path: str) -> set[str]:
    """All historical data-table names a (file, sheet) pair may occupy."""
    return {
        sanitize_table_name(file_name, sheet_name, file_path),
        sanitize_table_name(file_name, sheet_name),
        _legacy_truncated_table_name(file_name, sheet_name, file_path),
        _legacy_truncated_table_name(file_name, sheet_name),
    }


def _drop_data_tables_for_sheets(
    conn: sqlite3.Connection, file_name: str, file_path: str, sheet_names: list[str]
) -> None:
    for sheet_name in sheet_names:
        for table_name in _data_table_name_variants(file_name, sheet_name, file_path):
            quoted = table_name.replace('"', '""')
            conn.execute(f'DROP TABLE IF EXISTS "{quoted}";')


def _delete_file_scoped_rows(conn: sqlite3.Connection, file_path: str) -> None:
    for table_name in _FILE_SCOPED_TABLES:
        conn.execute(f'DELETE FROM "{table_name}" WHERE file_path = ?', (file_path,))


def begin_staged_ingest(
    live_conn: sqlite3.Connection,
    resolved_db_path: str,
    file_path: str,
    file_name: str,
    file_hash: str,
) -> tuple[int, str]:
    """Register a new STAGING version and return (version_id, staging_db_path)."""
    cursor = live_conn.execute(
        """
        INSERT INTO ingest_versions (file_path, file_name, file_hash, status, staging_db_path, started_at)
        VALUES (?, ?, ?, 'STAGING', '', ?)
        """,
        (file_path, file_name, file_hash, datetime.now().isoformat()),
    )
    version_id = int(cursor.lastrowid)
    staging_db_path = f"{resolved_db_path}.staging.v{version_id}.db"
    live_conn.execute(
        "UPDATE ingest_versions SET staging_db_path = ? WHERE version_id = ?",
        (staging_db_path, version_id),
    )
    live_conn.commit()
    _unlink_sqlite_files(staging_db_path)
    logger.info(
        "Staging-Ingestion v%s fuer '%s' begonnen (Staging-DB: %s)",
        version_id,
        file_name,
        staging_db_path,
    )
    return version_id, staging_db_path


def _mark_ingest_failed(
    live_conn: sqlite3.Connection, version_id: int, staging_db_path: str, error: BaseException | str
) -> None:
    """Mark a staged version FAILED and remove its staging database."""
    staging_conn = _OPEN_STAGING_CONNECTIONS.pop(version_id, None)
    if staging_conn is not None:
        try:
            staging_conn.close()
        except Exception:
            pass
    try:
        live_conn.execute(
            "UPDATE ingest_versions SET status = 'FAILED', error_text = ?, finished_at = ? WHERE version_id = ?",
            (str(error)[:2000], datetime.now().isoformat(), version_id),
        )
        live_conn.commit()
    except Exception as exc:
        logger.warning("FAILED-Status fuer Ingest-Version %s nicht persistierbar: %s", version_id, exc)
    _unlink_sqlite_files(staging_db_path)


def activate_staged_ingest(
    live_conn: sqlite3.Connection,
    version_id: int,
    staging_db_path: str,
    file_path: str,
    file_name: str,
) -> None:
    """Swap the staged version into the live database in ONE transaction.

    Inside a single BEGIN IMMEDIATE ... COMMIT: delete the previous version's
    rows and data tables, copy all staged per-file rows (name-addressed
    columns; surrogate ids reassigned), recreate the per-sheet data tables
    from the staging DDL, and flip the ingest_versions registry
    (old ACTIVE -> RETIRED, this version -> ACTIVE). A crash at any point
    rolls back to the previous version on the next connection.
    """
    live_conn.commit()
    previous_isolation = live_conn.isolation_level
    live_conn.isolation_level = None  # explicit transaction control (DDL included)
    try:
        live_conn.execute("ATTACH DATABASE ? AS staging", (staging_db_path,))
        try:
            live_conn.execute("BEGIN IMMEDIATE")
            try:
                old_sheets = [
                    row[0]
                    for row in live_conn.execute(
                        "SELECT sheet_name FROM schema_fingerprints WHERE file_path = ?",
                        (file_path,),
                    ).fetchall()
                ]
                staged_sheets = [
                    row[0]
                    for row in live_conn.execute(
                        "SELECT sheet_name FROM staging.schema_fingerprints WHERE file_path = ? ORDER BY id",
                        (file_path,),
                    ).fetchall()
                ]

                _drop_data_tables_for_sheets(live_conn, file_name, file_path, old_sheets)
                _delete_file_scoped_rows(live_conn, file_path)

                for table_name in _FILE_SCOPED_TABLES:
                    main_columns = [
                        row[1]
                        for row in live_conn.execute(f"PRAGMA main.table_info({table_name})").fetchall()
                    ]
                    staging_columns = {
                        row[1]
                        for row in live_conn.execute(f"PRAGMA staging.table_info({table_name})").fetchall()
                    }
                    skip_column = _AUTOID_COLUMNS.get(table_name)
                    columns = [
                        column
                        for column in main_columns
                        if column in staging_columns and column != skip_column
                    ]
                    if not columns:
                        continue
                    column_sql = ", ".join(f'"{column}"' for column in columns)
                    order_sql = f' ORDER BY "{skip_column}"' if skip_column else ""
                    live_conn.execute(
                        f'INSERT INTO main."{table_name}" ({column_sql}) '
                        f'SELECT {column_sql} FROM staging."{table_name}" WHERE file_path = ?{order_sql}',
                        (file_path,),
                    )

                for sheet_name in staged_sheets:
                    table_name = sanitize_table_name(file_name, sheet_name, file_path)
                    ddl_row = live_conn.execute(
                        "SELECT sql FROM staging.sqlite_master WHERE type = 'table' AND name = ?",
                        (table_name,),
                    ).fetchone()
                    if ddl_row is None or not ddl_row[0]:
                        raise RuntimeError(
                            f"Staging-Datentabelle fehlt fuer Blatt '{sheet_name}' ({table_name})"
                        )
                    quoted = table_name.replace('"', '""')
                    live_conn.execute(f'DROP TABLE IF EXISTS main."{quoted}"')
                    live_conn.execute(ddl_row[0])
                    live_conn.execute(
                        f'INSERT INTO main."{quoted}" SELECT * FROM staging."{quoted}"'
                    )

                now_iso = datetime.now().isoformat()
                live_conn.execute(
                    "UPDATE ingest_versions SET status = 'RETIRED', finished_at = ? "
                    "WHERE file_path = ? AND status = 'ACTIVE' AND version_id != ?",
                    (now_iso, file_path, version_id),
                )
                live_conn.execute(
                    "UPDATE ingest_versions SET status = 'ACTIVE', finished_at = ? WHERE version_id = ?",
                    (now_iso, version_id),
                )
                live_conn.execute("COMMIT")
            except Exception:
                try:
                    live_conn.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
        finally:
            live_conn.execute("DETACH DATABASE staging")
    finally:
        live_conn.isolation_level = previous_isolation
    logger.info("Ingest-Version v%s fuer '%s' aktiviert (alte Version ersetzt).", version_id, file_name)


def cleanup_staged_ingests(
    db_path: str | None = None, *, max_age_seconds: int = STAGING_ABANDON_AGE_SECONDS
) -> dict:
    """Cleanup task: abandon orphaned STAGING versions and remove staging files.

    STAGING registry rows older than max_age_seconds (a killed ingest never
    updates its row) become ABANDONED and their staging databases are deleted;
    FAILED rows get their leftover files removed as well. Unreferenced
    <engine_db>.staging.v*.db files older than max_age_seconds are swept too.
    Returns {"abandoned": n, "files_removed": m}.
    """
    resolved_db_path = str(db_path or get_engine_db_path())
    conn = get_db_connection(resolved_db_path)
    abandoned = 0
    files_removed = 0
    try:
        now = datetime.now()
        rows = conn.execute(
            "SELECT version_id, status, staging_db_path, started_at FROM ingest_versions "
            "WHERE status IN ('STAGING', 'FAILED')"
        ).fetchall()
        for version_id, status, staging_path, started_at in rows:
            if status == "STAGING":
                try:
                    age_seconds = (now - datetime.fromisoformat(started_at)).total_seconds()
                except (TypeError, ValueError):
                    age_seconds = max_age_seconds
                if age_seconds < max_age_seconds:
                    continue  # likely still in flight
                conn.execute(
                    "UPDATE ingest_versions SET status = 'ABANDONED', finished_at = ?, error_text = ? "
                    "WHERE version_id = ?",
                    (
                        now.isoformat(),
                        "Verwaiste Staging-Ingestion aufgeraeumt (Prozess wurde beendet).",
                        version_id,
                    ),
                )
                abandoned += 1
            if staging_path:
                files_removed += _unlink_sqlite_files(staging_path)
        conn.commit()

        in_flight = {
            row[0]
            for row in conn.execute(
                "SELECT staging_db_path FROM ingest_versions WHERE status = 'STAGING'"
            ).fetchall()
        }
        db_file = Path(resolved_db_path)
        for candidate in db_file.parent.glob(f"{db_file.name}.staging.v*"):
            base = str(candidate)
            for suffix in ("-wal", "-shm"):
                if base.endswith(suffix):
                    base = base[: -len(suffix)]
            if base in in_flight:
                continue
            try:
                age_seconds = time.time() - candidate.stat().st_mtime
                if age_seconds >= max_age_seconds:
                    candidate.unlink()
                    files_removed += 1
            except OSError as exc:
                logger.warning("Staging-Datei konnte nicht entfernt werden: %s (%s)", candidate, exc)
    finally:
        conn.close()
    if abandoned or files_removed:
        logger.info(
            "Staging-Aufraeumlauf: %s verwaiste Versionen, %s Dateien entfernt.",
            abandoned,
            files_removed,
        )
    return {"abandoned": abandoned, "files_removed": files_removed}


# ---------------------------------------------------------------------------
# Main discovery function
# ---------------------------------------------------------------------------

def discover_schema(file_path: str, db_path: str | None = None) -> dict:
    """
    Main entry point. Scans an Excel file, builds schema fingerprints,
    stores data in SQLite and ChromaDB.

    Args:
        file_path: Path to a .xlsx file.
        db_path:   Optional path to SQLite database (default: configured engine DB).

    Returns:
        dict with keys: file_name, sheets_processed, total_rows, total_chunks, errors
    """
    path = Path(file_path)

    # Validation
    if not path.exists():
        raise FileNotFoundError(f"Datei nicht gefunden: {file_path}")
    if path.suffix.lower() not in {".xlsx", ".xls"}:
        raise ValueError(
            f"Nicht unterstÃ¼tzter Dateityp: {path.suffix} â€” aktuell werden nur .xlsx-Dateien unterstÃ¼tzt."
        )

    file_name = path.name
    file_path_str = str(path.resolve())
    file_hash = compute_file_hash(file_path_str)

    logger.info(f"=== Verarbeitung gestartet: {file_name} ===")

    # Trust repair 2.2 (stage-then-swap): the new version is parsed into a
    # separate staging database and swapped into the live database in one
    # transaction only after the parse completed. A killed or failed ingest
    # leaves the previous version untouched and answering.
    resolved_db_path = str(db_path or get_engine_db_path())
    live_conn = get_db_connection(resolved_db_path)
    ingest_version, staging_db_path = begin_staged_ingest(
        live_conn, resolved_db_path, file_path_str, file_name, file_hash
    )
    try:
        return _discover_schema_staged(
            path,
            file_name,
            file_path_str,
            file_hash,
            live_conn,
            ingest_version,
            staging_db_path,
            db_path,
        )
    except BaseException as exc:
        _mark_ingest_failed(live_conn, ingest_version, staging_db_path, exc)
        raise
    finally:
        live_conn.close()


def _discover_schema_staged(
    path: Path,
    file_name: str,
    file_path_str: str,
    file_hash: str,
    live_conn: sqlite3.Connection,
    ingest_version: int,
    staging_db_path: str,
    db_path: str | None,
) -> dict:
    """Parse the workbook into the staging DB, then activate old->new atomically."""
    load_path = path
    temp_converted_path: Optional[Path] = None
    start_time = time.time()

    # All ingest writes below go to the STAGING database; the live database is
    # only touched by activate_staged_ingest after parsing completed.
    conn = get_db_connection(staging_db_path)
    _OPEN_STAGING_CONNECTIONS[ingest_version] = conn
    staged_chunks: list[dict] = []

    if path.suffix.lower() == ".xls":
        logger.info("Legacy-.xls wird temporaer nach .xlsx konvertiert: %s", file_name)
        load_path = Path(_convert_legacy_xls_to_xlsx(file_path_str))
        temp_converted_path = load_path

    # Values load fully via pandas/calamine (openpyxl is only used for formulas).
    # The former large-file fast path (silent 2000-row truncation) was removed
    # in trust repair 2.1: every workbook takes the lossless snapshot path.
    logger.info("Datei wird geladen (Werte)...")
    # A file that cannot be opened at all must refuse in German like every other
    # ingest failure. Without this, a truncated download, a zero-byte file, a
    # renamed text file or a non-workbook zip surfaced the raw third-party
    # `CalamineError: Cannot detect file format` — an English library traceback
    # in front of a German-speaking user, for the most ordinary mistake there is.
    try:
        if load_path.stat().st_size == 0:
            raise ValueError(
                f"Die Datei ist leer (0 Bytes) und enthaelt keine Arbeitsmappe: {file_name}"
            )
    except OSError as exc:
        raise ValueError(f"Die Datei konnte nicht gelesen werden: {file_name} ({exc})") from exc

    try:
        excel_file = pd.ExcelFile(load_path, engine="calamine")
    except PermissionError as exc:
        raise ValueError(
            f"Die Datei ist gesperrt und konnte nicht gelesen werden: {file_name}. "
            "Moeglicherweise ist sie noch in Excel geoeffnet - bitte schliessen und erneut versuchen."
        ) from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(
            f"Die Datei konnte nicht als Excel-Arbeitsmappe gelesen werden: {file_name}. "
            "Sie ist beschaedigt, unvollstaendig uebertragen oder keine echte Excel-Datei "
            f"({type(exc).__name__})."
        ) from exc
    wb = getattr(excel_file, "book", None)
    sheet_names = list(excel_file.sheet_names)
    excel_file.close()
    if wb is not None:
        try:
            wb.close()
        except (WorkbookClosed, AttributeError):
            pass
    wb = None

    # 2.4 formula completeness first-class: plan formula capture per sheet.
    # One oversized sheet no longer disables formula capture for the whole
    # workbook; every sheet's outcome is persisted in sheet_formula_status.
    formula_row_cap = get_formula_row_cap()
    oversized_formula_sheets: set[str] = set()
    if formula_row_cap is not None:
        for sheet_name in sheet_names:
            probe_df = pd.read_excel(
                load_path, sheet_name=sheet_name, nrows=formula_row_cap + 1, engine="calamine", header=None
            )
            if int(probe_df.shape[0] or 0) > formula_row_cap:
                oversized_formula_sheets.add(sheet_name)

    wb_formulas = None
    if temp_converted_path is not None:
        xls_reason_de = (
            "Legacy-.xls-Datei: Formeln gehen bei der Konvertierung verloren "
            "und wurden nicht erfasst. Antworten basieren nur auf Werten."
        )
        formula_capture_plans = {
            sheet_name: {"mode": "none", "reason_de": xls_reason_de} for sheet_name in sheet_names
        }
        logger.warning("Formelerfassung fuer %s: NOT_LOADED (Legacy-.xls).", file_name)
    elif not oversized_formula_sheets:
        try:
            logger.info("Datei wird geladen (Formeln)...")
            wb_formulas = openpyxl.load_workbook(load_path, data_only=False, read_only=False)
            formula_capture_plans = {sheet_name: {"mode": "full"} for sheet_name in sheet_names}
        except Exception as load_exc:
            # Formula capture is enrichment, values are the numeric truth: a
            # failed formula load no longer fails the whole ingest. The state
            # is persisted NOT_LOADED per sheet and surfaced in health.
            failure_reason_de = (
                f"Formeln konnten nicht geladen werden ({load_exc}). "
                "Der Import wurde nur mit Werten fortgesetzt."
            )
            formula_capture_plans = {
                sheet_name: {"mode": "none", "reason_de": failure_reason_de}
                for sheet_name in sheet_names
            }
            logger.warning(
                "Formel-Load fehlgeschlagen fuer %s - Ingest laeuft nur mit Werten weiter: %s",
                file_name,
                load_exc,
            )
    else:
        logger.warning(
            "Formel-Zeilenlimit %s ueberschritten (%s): Formeln werden pro Blatt gestreamt "
            "erfasst; betroffene Blaetter werden PARTIAL: %s",
            formula_row_cap,
            file_name,
            ", ".join(sorted(oversized_formula_sheets)),
        )
        formula_capture_plans = _plan_streamed_formula_capture(
            load_path, sheet_names, oversized_formula_sheets, formula_row_cap
        )

    result = {
        "file_name": file_name,
        "file_path": file_path_str,
        "sheets_processed": 0,
        "sheet_names": [],
        "total_rows": 0,
        "total_chunks": 0,
        "raw_snapshot": {},
        "incomplete_sheets": {},
        "errors": [],
    }

    if not sheet_names:
        if wb_formulas is not None:
            wb_formulas.close()
        conn.close()
        _OPEN_STAGING_CONNECTIONS.pop(ingest_version, None)
        if temp_converted_path is not None:
            temp_converted_path.unlink(missing_ok=True)
        raise ValueError(f"Keine BlÃ¤tter in der Datei gefunden: {file_name}")

    snapshot_counts, incomplete_sheets = capture_lossless_workbook_snapshot(
        conn,
        file_path_str,
        file_name,
        file_hash,
        sheet_names,
        load_path,
        wb_formulas,
        formula_capture_plans,
    )
    result["raw_snapshot"] = snapshot_counts
    result["incomplete_sheets"] = dict(incomplete_sheets)
    for incomplete_name, incomplete_reason in incomplete_sheets.items():
        result["errors"].append(f"Blatt '{incomplete_name}' INCOMPLETE: {incomplete_reason}")
    logger.info(
        "Rohsnapshot gespeichert: %s Zellen, %s Block-Zuordnungen, %s BlÃ¶cke, %s zusammengefÃ¼hrte Bereiche, %s definierte Namen, %s Formelreferenzen, %s kanonische Fakten",
        snapshot_counts["non_empty_cell_count"],
        snapshot_counts["block_cell_link_count"],
        snapshot_counts["block_count"],
        snapshot_counts["merged_range_count"],
        snapshot_counts["defined_name_count"],
        snapshot_counts["formula_reference_count"],
        snapshot_counts["canonical_fact_count"],
    )

    # Check Ollama availability once
    ollama_ok = ollama_available()
    if not ollama_ok:
        logger.warning("Ollama ist nicht erreichbar â€” semantische Beschreibungen werden Ã¼bersprungen.")

    # Process each sheet
    for sheet_name in sheet_names:
        if sheet_name in incomplete_sheets:
            logger.warning(
                "Blatt '%s' ist INCOMPLETE (Zeilenlimit) - abgeleitete Ingestion wird uebersprungen.",
                sheet_name,
            )
            continue
        logger.info(f"--- Verarbeite Blatt: '{sheet_name}' ---")

        try:
            ws_formulas = wb_formulas[sheet_name] if wb_formulas is not None else None
            sheet_cells = _load_snapshot_sheet_cells(conn, file_path_str, sheet_name)

            # Skip tiny sheets
            snapshot_max_row = max((int(cell["row_index"]) for cell in sheet_cells), default=0)
            if snapshot_max_row < 2:
                logger.warning(f"Blatt '{sheet_name}' hat weniger als 2 Zeilen â€” wird Ã¼bersprungen.")
                continue

            # Detect headers
            header_row_idx, headers = detect_header_row(sheet_cells)
            if not headers or not any(h.strip() for h in headers):
                logger.warning(f"Blatt '{sheet_name}' â€” keine Ãœberschriften erkannt, wird Ã¼bersprungen.")
                continue

            # Detect features
            pivot_present = has_pivot_tables(ws_formulas) if ws_formulas is not None else False
            merged = get_merged_ranges(ws_formulas) if ws_formulas is not None else []

            if pivot_present:
                logger.info(f"Pivot-Tabelle erkannt in '{sheet_name}' â€” gecachte Werte werden extrahiert.")

            # Rebuild sheet data from the persisted snapshot so there is only one authority.
            df, source_rows = extract_sheet_data(sheet_cells, header_row_idx)
            headers = list(df.columns)
            data_start_row = header_row_idx + 2  # 1-based, row after header

            # Get semantic descriptions from Ollama for the normalized SQL headers
            if ollama_ok:
                semantic_desc = get_semantic_descriptions(headers)
            else:
                semantic_desc = {h: h for h in headers}

            # Infer types
            data_types = infer_column_types(df)

            # Extract entity and validation hints for later workbook-level reasoning.
            sheet_entities, entity_metadata = extract_sheet_entities(
                file_path_str,
                file_name,
                sheet_name,
                df,
                headers,
            )
            replace_sheet_entities(conn, file_path_str, file_name, sheet_name, sheet_entities)
            logger.info(
                "Entitaeten fuer Blatt '%s' extrahiert: %s (validiert=%s)",
                sheet_name,
                entity_metadata.get("entity_count", 0),
                entity_metadata.get("has_validated_figures", False),
            )

            # Store schema fingerprint
            conn.execute(
                """
                INSERT OR REPLACE INTO schema_fingerprints
                (file_path, file_name, sheet_name, raw_headers, semantic_descriptions,
                 data_types, row_count, col_count, has_pivot_table, header_row_index,
                 data_start_row, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_path_str,
                    file_name,
                    sheet_name,
                    json.dumps(headers, ensure_ascii=False),
                    json.dumps(semantic_desc, ensure_ascii=False),
                    json.dumps(data_types, ensure_ascii=False),
                    len(df),
                    len(df.columns),
                    1 if pivot_present else 0,
                    header_row_idx,
                    data_start_row,
                    datetime.now().isoformat(),
                ),
            )
            conn.commit()

            # Create SQLite data table with persisted real coordinates (2.3)
            table_name = sanitize_table_name(file_name, sheet_name, file_path_str)
            create_data_table(conn, table_name, df, source_rows)
            replace_sheet_column_map(
                conn, file_path_str, file_name, sheet_name, headers, header_row_idx
            )

            # Create ChromaDB chunks
            if pivot_present or len(df) < 20:
                # Pivot/summary sheets: chunk by section
                chunks = chunk_summary_sheet(
                    df,
                    file_path_str,
                    file_name,
                    sheet_name,
                    headers,
                    pivot_present,
                )
            else:
                # Data sheets: chunk by row groups
                chunks = chunk_data_sheet(
                    df,
                    file_path_str,
                    file_name,
                    sheet_name,
                    headers,
                    semantic_desc,
                    pivot_present,
                )

            # Chunks are staged in memory and only embedded into Chroma after
            # the SQLite swap committed (trust repair 2.2).
            staged_chunks.extend(chunks)
            chunks_added = len(chunks)
            logger.info(
                f"[SCHEMA] Blatt '{sheet_name}': {chunks_added} Chunks fuer die Aktivierung gestaged."
            )

            result["sheets_processed"] += 1
            result["sheet_names"].append(sheet_name)
            result["total_rows"] += len(df)
            result["total_chunks"] += chunks_added

            logger.info(
                f"Blatt '{sheet_name}' abgeschlossen: "
                f"{len(df)} Zeilen, {len(headers)} Spalten, "
                f"{chunks_added} Chunks erstellt"
                f"{', Pivot-Tabelle' if pivot_present else ''}"
                f"{f', {len(merged)} zusammengefÃ¼hrte Bereiche' if merged else ''}"
            )

        except Exception as e:
            error_msg = f"Fehler bei Blatt '{sheet_name}': {e}"
            logger.error(error_msg)
            result["errors"].append(error_msg)

    update_file_index(conn, file_path_str, file_name, file_hash)

    # Cleanup: close the staging connection so the staging file is durable
    # before the fault point and the swap.
    if wb_formulas is not None:
        wb_formulas.close()
    conn.commit()
    conn.close()
    _OPEN_STAGING_CONNECTIONS.pop(ingest_version, None)
    if temp_converted_path is not None:
        temp_converted_path.unlink(missing_ok=True)

    if result["sheets_processed"] == 0 and not incomplete_sheets:
        raise ValueError(f"Keine verwertbaren BlÃ¤tter in der Datei gefunden: {file_name}")

    # Acceptance fault point (PROJECT.md 5, 2.2): a kill here must leave the
    # previous version answering - staging is complete, live is untouched.
    _fault_injection_point("before_activate")

    activate_staged_ingest(live_conn, ingest_version, staging_db_path, file_path_str, file_name)
    result["ingest_version"] = ingest_version

    # Chroma chunks are replaced only after the SQLite swap committed. The
    # side store is not transactional with SQLite: a kill in between leaves
    # stale chunks, SQLite stays the numeric authority, and the next
    # successful ingest of the file reconciles the chunks.
    chunks_added_total = 0
    collection = None
    try:
        chroma_client = get_chroma_client()
        collection_name = get_chroma_collection_name(CHROMA_COLLECTION_BASE)
        collection = chroma_client.get_or_create_collection(
            name=collection_name,
            metadata={"description": f"LocalKI Tax Document Chunks ({collection_name})"},
        )
    except Exception as exc:
        logger.warning("ChromaDB ist nicht verfuegbar - Chunk-Austausch wird uebersprungen: %s", exc)
    if collection is not None:
        delete_chunks_for_file(collection, file_path_str, file_name)
        if staged_chunks:
            logger.info(f"[SCHEMA] {len(staged_chunks)} Chunks werden eingebettet...")
        chunks_added_total = populate_chromadb(staged_chunks, collection, True)
    result["total_chunks"] = chunks_added_total

    _unlink_sqlite_files(staging_db_path)
    try:
        cleanup_staged_ingests(db_path)
    except Exception as exc:
        logger.warning("Staging-Aufraeumlauf uebersprungen: %s", exc)

    result["health_report"] = build_health_report(db_path, file_path_str)

    elapsed = time.time() - start_time

    logger.info(
        f"=== Verarbeitung abgeschlossen: {file_name} ===\n"
        f"    BlÃ¤tter verarbeitet: {result['sheets_processed']}\n"
        f"    Gesamtzeilen: {result['total_rows']}\n"
        f"    ChromaDB-Chunks: {result['total_chunks']}\n"
        f"    Rohsnapshot-Zellen: {result['raw_snapshot'].get('non_empty_cell_count', 0)}\n"
        f"    Rohsnapshot-BlÃ¶cke: {result['raw_snapshot'].get('block_count', 0)}\n"
        f"    Rohsnapshot-Formelreferenzen: {result['raw_snapshot'].get('formula_reference_count', 0)}\n"
        f"    Rohsnapshot-Block-Zuordnungen: {result['raw_snapshot'].get('block_cell_link_count', 0)}\n"
        f"    Rohsnapshot-BlÃ¶cke mit Caption: {result['raw_snapshot'].get('caption_block_count', 0)}\n"
        f"    Rohsnapshot-Nichtzugeordnete Zellen: {result['raw_snapshot'].get('unassigned_cell_count', 0)}\n"
        f"    Rohsnapshot-Layouts (Zeilen/Spalten): "
        f"{result['raw_snapshot'].get('row_layout_count', 0)}/"
        f"{result['raw_snapshot'].get('column_layout_count', 0)}\n"
        f"    Rohsnapshot-Profile (Zeilen/Spalten): "
        f"{result['raw_snapshot'].get('row_profile_count', 0)}/"
        f"{result['raw_snapshot'].get('column_profile_count', 0)}\n"
        f"    Kanonische Fakten: {result['raw_snapshot'].get('canonical_fact_count', 0)}\n"
        f"    Rohsnapshot-Zeichenobjekte (Bilder/Charts): "
        f"{result['raw_snapshot'].get('drawing_object_count', 0)} "
        f"({result['raw_snapshot'].get('image_count', 0)}/"
        f"{result['raw_snapshot'].get('chart_count', 0)})\n"
        f"    Dauer: {elapsed:.1f} Sekunden\n"
        f"    Fehler: {len(result['errors'])}"
    )

    return result


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """CLI entry point â€” accepts file path or directory as argument."""
    if len(sys.argv) < 2:
        print("Verwendung: python schema_discovery.py <Dateipfad oder Ordner>")
        print("Beispiel:   python schema_discovery.py meine_datei.xlsx")
        print("Beispiel:   python schema_discovery.py ./excel_dateien/")
        sys.exit(1)

    target = Path(sys.argv[1])

    if target.is_dir():
        files = list(target.glob("*.xlsx"))
        if not files:
            print(f"Keine Excel-Dateien im Ordner gefunden: {target}")
            sys.exit(1)
        print(f"{len(files)} Excel-Datei(en) gefunden in: {target}")
        for f in files:
            try:
                discover_schema(str(f))
            except Exception as e:
                logger.error(f"Fehler bei '{f.name}': {e}")
    elif target.is_file():
        discover_schema(str(target))
    else:
        print(f"Pfad nicht gefunden: {target}")
        sys.exit(1)


if __name__ == "__main__":

    def test_german_numbers() -> None:
        """Validate German number normalization â€” 8 required cases + extras."""
        cases = [
            # (input,              expected,         label)
            (42,                   42,               "plain int passthrough"),
            (3.14,                 3.14,             "plain float passthrough"),
            ("1.234,56",           1234.56,          "full German: 1.234,56"),
            ("1.234.567,89",       1234567.89,       "full German: 1.234.567,89"),
            ("12,5",               12.5,             "simple German decimal: 12,5"),
            ("Ja, nein",           "Ja, nein",       "German text with comma â€” no mangle"),
            ("",                   "",               "empty string passthrough"),
            (None,                 None,             "None passthrough"),
            # --- bonus cases ---
            ("-1.234,56",          -1234.56,         "negative full German"),
            ("-12,5",              -12.5,            "negative simple decimal"),
            ("0,75",               0.75,             "zero-prefix decimal"),
            ("hello",              "hello",          "plain string passthrough"),
            ("100.000",            100000.0,         "thousands-only no decimal"),
            ("2024",               "2024",           "four-digit string â€” not mangled"),
        ]

        passed = 0
        failed = 0
        for raw, expected, label in cases:
            result = normalize_german_number(raw)
            # Compare with tolerance for floats
            if isinstance(expected, float) and isinstance(result, float):
                ok = abs(result - expected) < 1e-9
            else:
                ok = result == expected
            status = "PASS" if ok else "FAIL"
            if not ok:
                failed += 1
                print(f"  {status}: {label:45s} | input={raw!r:20s} | expected={expected!r:15s} | got={result!r}")
            else:
                passed += 1
                print(f"  {status}: {label:45s} | input={raw!r:20s} | got={result!r}")

        print(f"\n{'='*60}")
        print(f"  Results: {passed} passed, {failed} failed out of {passed + failed}")
        if failed == 0:
            print("  ALL TESTS PASSED")
        print(f"{'='*60}")

    # If invoked with --test flag, run tests instead of normal CLI
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        test_german_numbers()
    elif len(sys.argv) > 1 and sys.argv[1] == "--confirm-fact":
        if len(sys.argv) < 5:
            print("Verwendung: python schema_discovery.py --confirm-fact <Datei.xlsx> <Blattname> <Quellzelle>")
            sys.exit(1)
        confirmed = confirm_canonical_label_mapping(sys.argv[2], sys.argv[3], sys.argv[4])
        print(
            "Bestaetigte Label-Zuordnung gespeichert: "
            f"{confirmed['label_normalized']} -> {confirmed['canonical_label']}"
        )
    else:
        main()

