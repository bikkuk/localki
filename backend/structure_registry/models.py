"""
Pydantic models for the Structure Registry.
Blueprint §24.2 Step 1.
"""
from __future__ import annotations

import uuid
from typing import Literal, Optional
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Taxonomy labels — all valid values for ColumnMapping.canonical_label.
# Source: Blueprint Section 23 (canonical taxonomy).
# LLM must assign exactly one of these; 'unknown' if no match.
# ---------------------------------------------------------------------------

CanonicalLabel = Literal[
    # 23.1 Date and Period
    "date", "period_start", "period_end", "fiscal_year", "month", "quarter",
    # 23.2 Identification
    "document_number", "account_number", "account_name", "cost_center",
    "client_id", "vendor_id", "employee_id", "project_id",
    # 23.3 Amount and Quantity
    "amount", "amount_net", "amount_gross", "amount_tax", "tax_rate",
    "quantity", "unit_price", "discount", "total", "subtotal",
    "balance", "debit", "credit", "budget", "actual", "variance",
    # 23.4 Description and Classification
    "description", "category", "payment_method", "currency_code",
    "unit", "note", "status",
    # 23.5 Reference and Linkage
    "reference_number", "iban", "bic", "tax_id", "cost_type", "profit_center",
    # 23.6 Fallback
    "unknown",
]

ColumnType = Literal["date", "currency", "integer", "float", "text", "boolean", "mixed"]


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------

class TableRegion(BaseModel):
    """Bounding box of a detected table within a sheet (0-based row/col indices)."""
    top_row: int
    bottom_row: int
    left_col: int
    right_col: int
    fill_rate: float = Field(ge=0.0, le=1.0)


class ColumnMapping(BaseModel):
    """Maps one physical column to a canonical taxonomy label."""
    col_index: int
    raw_header: str
    canonical_label: CanonicalLabel = "unknown"
    inferred_type: ColumnType = "text"
    is_total_col: bool = False
    needs_review: bool = False  # set True when canonical_label == 'unknown'


class SheetTemplate(BaseModel):
    """Template for a single sheet within a workbook."""
    sheet_name_pattern: str
    header_row: int
    column_mappings: list[ColumnMapping] = Field(default_factory=list)
    total_row_indices: list[int] = Field(default_factory=list)
    table_regions: list[TableRegion] = Field(default_factory=list)


class SheetProposal(BaseModel):
    """Detector output for a single sheet (before confirmation)."""
    sheet_name: str
    header_row: int
    column_mappings: list[ColumnMapping] = Field(default_factory=list)
    total_row_indices: list[int] = Field(default_factory=list)
    table_regions: list[TableRegion] = Field(default_factory=list)
    fill_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    flags: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Core registry models
# ---------------------------------------------------------------------------

class StructureTemplate(BaseModel):
    """
    A confirmed, reusable template stored in the Structure Registry.
    Blueprint §23 Table 23 (field list) + G-1 (template_id provenance).
    """
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    sheet_templates: list[SheetTemplate] = Field(default_factory=list)
    # structure_embedding stored via sqlite-vec — NOT a field here (C-1)
    confidence_on_creation: float = Field(default=0.0, ge=0.0, le=1.0)
    times_matched: int = 0
    times_corrected: int = 0
    source_hint: Optional[str] = None  # e.g. 'DATEV export', 'SAP', 'custom'
    skeleton_text_full: str = ""       # uncapped; stored in SQLite for display
    skeleton_text_llm: str = ""        # capped at 3500 chars; used for embedding
    was_auto_matched: bool = False
    match_score_on_last_use: Optional[float] = None


class StructureProposal(BaseModel):
    """
    Output of the Structure Detector before confirmation.
    Passed to the Similarity Matcher and then to the confirmation flow.
    """
    file_path: str
    file_hash: str
    sheets: list[SheetProposal] = Field(default_factory=list)
    overall_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    flags: list[str] = Field(default_factory=list)
    skeleton_text_full: str = ""
    skeleton_text_llm: str = ""        # 3500-char capped slice for LLM/embedding


class MatchResult(BaseModel):
    """Return value of StructureMatcher.match()."""
    matched: bool
    score: float
    template_id: Optional[str] = None
    template: Optional[StructureTemplate] = None
    was_auto_matched: bool = False   # True when score >= 0.88 (C-3)
    force_redetect: bool = False     # G-5: caller requested full re-detection
