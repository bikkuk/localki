"""
Excel Ingestor — Blueprint §22.2 C-2 Step 8.

Reads an Excel workbook using openpyxl exclusively (Bug 1: no pandas — avoids
pandas/snapshot divergence). Produces CanonicalFact records per sheet, with
total rows excluded from aggregation (Bug 2). The confidence gate is the
caller's responsibility: only chunks that pass settings.min_retrieval_score
reach the LLM (Bug 3 — enforced in service.search / rag_agent).

Public API
----------
    ingest_excel(file_path, proposal, template_id) -> ExcelIngestResult
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import openpyxl
from openpyxl.cell.cell import Cell

from structure_registry.models import CanonicalLabel, SheetProposal, StructureProposal

logger = logging.getLogger(__name__)

# Numeric canonical labels — used to decide whether to aggregate a column
_NUMERIC_LABELS: frozenset[str] = frozenset({
    "amount", "amount_net", "amount_gross", "amount_tax", "tax_rate",
    "quantity", "unit_price", "discount", "total", "subtotal",
    "balance", "debit", "credit", "budget", "actual", "variance",
})

# Date-like canonical labels
_DATE_LABELS: frozenset[str] = frozenset({
    "date", "period_start", "period_end",
})


@dataclass
class CanonicalFact:
    """
    A single extracted fact from a sheet column.

    For numeric columns: value = sum of non-total data rows (Bug 2 fix — total
    rows excluded via SheetProposal.total_row_indices).
    For text / id columns: value = list of unique non-empty values (up to 20).
    For date columns: value = (min_date, max_date) as ISO strings.
    """
    sheet_name: str
    col_index: int
    raw_header: str
    canonical_label: str
    value: object           # float | list[str] | tuple[str, str] | None
    row_count: int          # number of data rows used (excludes header + totals)
    template_id: Optional[str] = None   # G-1 provenance


@dataclass
class ExcelIngestResult:
    """Return value of ingest_excel()."""
    file_path: str
    file_hash: str
    template_id: Optional[str]
    facts: list[CanonicalFact] = field(default_factory=list)
    sheet_names: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    # Serialisable summary for RAG text chunk generation
    def to_text_chunks(self) -> list[str]:
        """
        Convert facts to plain-text chunks suitable for embedding and retrieval.
        One chunk per sheet — keeps related facts together for context.
        """
        chunks: list[str] = []
        by_sheet: dict[str, list[CanonicalFact]] = {}
        for f in self.facts:
            by_sheet.setdefault(f.sheet_name, []).append(f)

        for sheet_name, sheet_facts in by_sheet.items():
            lines = [f"Tabellenblatt: {sheet_name}"]
            for fact in sheet_facts:
                lines.append(_format_fact(fact))
            chunks.append("\n".join(lines))
        return chunks


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def ingest_excel(
    file_path: Path,
    proposal: StructureProposal,
    template_id: Optional[str] = None,
) -> ExcelIngestResult:
    """
    Extract canonical facts from an Excel file using openpyxl.

    Uses the StructureProposal (from the Structure Registry pipeline) to know
    which rows are headers, which are totals (excluded — Bug 2 fix), and what
    each column's canonical label is.

    Bug 1 fix: reads data via openpyxl (same library as detector) — no pandas.
    Bug 2 fix: skips rows whose 1-based index is in SheetProposal.total_row_indices.
    Bug 3: confidence gate lives in service.search / rag_agent — not duplicated here.
    """
    result = ExcelIngestResult(
        file_path=str(file_path),
        file_hash=proposal.file_hash,
        template_id=template_id,
    )

    try:
        wb = openpyxl.load_workbook(file_path, data_only=True)
    except Exception as exc:
        result.warnings.append(f"cannot open workbook: {exc}")
        return result

    for sp in proposal.sheets:
        if sp.sheet_name not in wb.sheetnames:
            result.warnings.append(f"sheet '{sp.sheet_name}' not found in workbook")
            continue

        result.sheet_names.append(sp.sheet_name)
        ws = wb[sp.sheet_name]

        try:
            sheet_facts = _extract_sheet_facts(ws, sp, template_id)
            result.facts.extend(sheet_facts)
        except Exception as exc:
            result.warnings.append(f"sheet '{sp.sheet_name}' extraction failed: {exc}")
            logger.warning("excel_ingestor: sheet %s failed: %s", sp.sheet_name, exc)

    return result


# ---------------------------------------------------------------------------
# Sheet-level extraction
# ---------------------------------------------------------------------------

def _extract_sheet_facts(
    ws,
    sp: SheetProposal,
    template_id: Optional[str],
) -> list[CanonicalFact]:
    """
    Extract facts from one sheet using the SheetProposal for structural guidance.

    Rows are 1-based in openpyxl. The header row is sp.header_row (1-based).
    Data rows start at sp.header_row + 1.
    Total rows are sp.total_row_indices (1-based) — skipped for aggregation.
    """
    if not sp.column_mappings:
        return []

    total_rows: frozenset[int] = frozenset(sp.total_row_indices)
    header_row_1based = sp.header_row  # already 1-based from detector

    # Collect per-column accumulators
    # col_index in ColumnMapping is 0-based; openpyxl is 1-based
    accumulators: dict[int, _ColAccumulator] = {
        cm.col_index: _ColAccumulator(cm.canonical_label)
        for cm in sp.column_mappings
    }

    max_row = ws.max_row or 0
    for row_1based in range(header_row_1based + 1, max_row + 1):
        if row_1based in total_rows:
            continue  # Bug 2 fix: exclude total rows from aggregation

        for cm in sp.column_mappings:
            col_1based = cm.col_index + 1  # convert 0-based → 1-based
            cell: Cell = ws.cell(row=row_1based, column=col_1based)
            accumulators[cm.col_index].feed(cell.value)

    facts: list[CanonicalFact] = []
    for cm in sp.column_mappings:
        acc = accumulators[cm.col_index]
        value = acc.result()
        if value is None:
            continue
        facts.append(CanonicalFact(
            sheet_name=sp.sheet_name,
            col_index=cm.col_index,
            raw_header=cm.raw_header,
            canonical_label=cm.canonical_label,
            value=value,
            row_count=acc.row_count,
            template_id=template_id,
        ))

    return facts


# ---------------------------------------------------------------------------
# Per-column accumulator
# ---------------------------------------------------------------------------

class _ColAccumulator:
    """Accumulates cell values for one column."""

    def __init__(self, canonical_label: str) -> None:
        self.label = canonical_label
        self.row_count = 0
        self._numeric_sum: float = 0.0
        self._numeric_count: int = 0
        self._text_values: list[str] = []
        self._dates: list[datetime] = []

    def feed(self, raw_value: object) -> None:
        if raw_value is None or str(raw_value).strip() == "":
            return
        self.row_count += 1

        if self.label in _NUMERIC_LABELS:
            parsed = _parse_number(raw_value)
            if parsed is not None:
                self._numeric_sum += parsed
                self._numeric_count += 1

        elif self.label in _DATE_LABELS:
            if isinstance(raw_value, datetime):
                self._dates.append(raw_value)

        else:
            # text / id / status / etc. — collect unique values up to 20
            sv = str(raw_value).strip()
            if sv and sv not in self._text_values:
                if len(self._text_values) < 20:
                    self._text_values.append(sv)

    def result(self) -> object:
        if self.label in _NUMERIC_LABELS:
            if self._numeric_count == 0:
                return None
            return round(self._numeric_sum, 4)

        if self.label in _DATE_LABELS:
            if not self._dates:
                return None
            min_d = min(self._dates).date().isoformat()
            max_d = max(self._dates).date().isoformat()
            return (min_d, max_d)

        if not self._text_values:
            return None
        return self._text_values


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_number(value: object) -> Optional[float]:
    """Parse a cell value to float. Handles int, float, and German-formatted strings."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        # Strip currency symbols and whitespace
        s = value.strip().replace("€", "").replace("EUR", "").strip()
        # German decimal: "1.234,56" → "1234.56"
        if "," in s and "." in s:
            s = s.replace(".", "").replace(",", ".")
        elif "," in s:
            s = s.replace(",", ".")
        try:
            return float(s)
        except ValueError:
            return None
    return None


def _format_fact(fact: CanonicalFact) -> str:
    """Format a CanonicalFact as a human-readable line for a text chunk."""
    label = fact.canonical_label
    header = fact.raw_header or f"Spalte {fact.col_index}"
    value = fact.value

    if label in _NUMERIC_LABELS:
        return f"  {header} ({label}): {value:,.2f} (aus {fact.row_count} Zeilen)"
    if label in _DATE_LABELS and isinstance(value, tuple):
        return f"  {header} ({label}): {value[0]} bis {value[1]}"
    if isinstance(value, list):
        preview = ", ".join(str(v) for v in value[:5])
        more = f" (+{len(value)-5} weitere)" if len(value) > 5 else ""
        return f"  {header} ({label}): {preview}{more}"
    return f"  {header} ({label}): {value}"
