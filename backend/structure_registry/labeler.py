"""
LLM column classifier — Blueprint §11.2 Step 7, §22.11 R-2, §24.2 Step 6.

Calls qwen2.5:14b via Ollama to map each detected column header to exactly
one canonical label from the Section 23 taxonomy.

Public API
----------
    classify(proposal, ...)            -> StructureProposal   (async)
    classify_sync(proposal, ...)       -> StructureProposal   (sync, for testing)

Fallback (R-2): on any Ollama failure OR out-of-taxonomy label, all columns
for that sheet are marked canonical_label='unknown'. Never raises.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from copy import deepcopy
from typing import get_args

import httpx

from .models import CanonicalLabel, ColumnMapping, SheetProposal, StructureProposal

logger = logging.getLogger(__name__)

# All valid label strings, derived from the Literal at import time
_VALID_LABELS: frozenset[str] = frozenset(get_args(CanonicalLabel))

# LLM call settings (C-4: 3,500-char cap on skeleton slice is enforced in skeleton.py)
_LLM_TIMEOUT = 90.0           # seconds — labeling can be slower than a chat turn
_COLUMN_LIST_CAP = 3_000      # chars for the column-list section of the prompt

# ---------------------------------------------------------------------------
# Canonical taxonomy with German variants (Blueprint §23 — embedded in prompt
# so the LLM can match German headers to canonical English labels).
# ---------------------------------------------------------------------------
_TAXONOMY_BLOCK = """\
CANONICAL LABEL    | GERMAN VARIANTS (examples)
date               | Datum, Belegdatum, Buchungsdatum, Rechnungsdatum
period_start       | Zeitraum von, Periode von, Von
period_end         | Zeitraum bis, Periode bis, Bis
fiscal_year        | Geschäftsjahr, GJ, Jahr
month              | Monat
quarter            | Quartal, Q1/Q2/Q3/Q4
document_number    | Belegnummer, Rechnungsnummer, Buchungsnummer, Nr.
account_number     | Kontonummer, Konto
account_name       | Kontobezeichnung, Kontoname
cost_center        | Kostenstelle, KST
client_id          | Kundennummer, Debitorennummer, Kd.-Nr.
vendor_id          | Lieferantennummer, Kreditorennummer
employee_id        | Personalnummer, Mitarbeiter-Nr.
project_id         | Projektnummer, Projekt-Nr.
amount             | Betrag, Rechnungsbetrag, Wert
amount_net         | Nettobetrag, Netto, Betrag netto
amount_gross       | Bruttobetrag, Brutto, Betrag brutto
amount_tax         | Steuerbetrag, MwSt.-Betrag, USt.-Betrag
tax_rate           | Steuersatz, MwSt.-Satz, USt.-Satz, %
quantity           | Menge, Anzahl, Stück, Stk., Einheiten
unit_price         | Einzelpreis, Preis pro Einheit, EP
discount           | Rabatt, Skonto, Nachlass
total              | Gesamt, Summe, Total, Gesamt-Betrag
subtotal           | Zwischensumme, Teilsumme
balance            | Saldo, Kontostand, Stand
debit              | Soll, Lastschrift
credit             | Haben, Gutschrift
budget             | Budget, Ansatz, Planwert
actual             | Ist, Istwert, Tatsächlich
variance           | Abweichung, Differenz
description        | Beschreibung, Bezeichnung, Text, Buchungstext
category           | Kategorie, Art, Typ
payment_method     | Zahlungsart, Zahlungsmittel
currency_code      | Währung, Währungscode, Devisen
unit               | Einheit, ME, Maßeinheit
note               | Notiz, Hinweis, Anmerkung, Kommentar
status             | Status, Zustand
reference_number   | Referenz, Ref.-Nr., Auftragsnummer
iban               | IBAN
bic                | BIC, SWIFT
tax_id             | Steuernummer, USt-IdNr., UID
cost_type          | Kostenart
profit_center      | Profitcenter, Ergebnisbereich
unknown            | (none of the above apply)\
"""

_SYSTEM_PROMPT = (
    "You are a spreadsheet column classifier for German tax and accounting documents. "
    "Return ONLY valid JSON. No explanation, no markdown."
)

_USER_TEMPLATE = """\
Classify each spreadsheet column into exactly one canonical label.

TAXONOMY (use exactly these labels):
{taxonomy}

COLUMNS TO CLASSIFY:
{column_list}

Return ONLY a JSON object with this structure — keys are sheet names, values are
objects mapping column index (as a string) to the canonical label:
{{
  "SheetName": {{"1": "label", "2": "label"}},
  ...
}}

Rules:
- Assign exactly one label per column from the taxonomy above.
- Use "unknown" if no label fits.
- Never generate labels outside the taxonomy.
- Column index keys must be strings (e.g. "1", "2").
"""


# ---------------------------------------------------------------------------
# Public async API
# ---------------------------------------------------------------------------

async def classify(
    proposal: StructureProposal,
    ollama_base_url: str | None = None,
    ollama_chat_model: str | None = None,
) -> StructureProposal:
    """
    Async wrapper — non-blocking in a FastAPI / asyncio context.
    Runs the synchronous httpx call in a thread pool via asyncio.to_thread().
    Endpoint/model default to app settings (trust repair 2.5) — resolved in
    classify_sync at call time.
    """
    return await asyncio.to_thread(
        classify_sync, proposal, ollama_base_url, ollama_chat_model
    )


# ---------------------------------------------------------------------------
# Sync implementation (also usable directly from tests / daemon threads)
# ---------------------------------------------------------------------------

def classify_sync(
    proposal: StructureProposal,
    ollama_base_url: str | None = None,
    ollama_chat_model: str | None = None,
) -> StructureProposal:
    """
    Call the configured chat model to label columns. Returns an updated
    StructureProposal. On any failure the original proposal is returned
    unchanged (all ColumnMappings already default to canonical_label='unknown').
    Endpoint/model default to ``app.core.config.settings`` (trust repair 2.5).
    """
    sheets_with_cols = [sp for sp in proposal.sheets if sp.column_mappings]
    if not sheets_with_cols:
        return proposal

    if ollama_base_url is None or ollama_chat_model is None:
        from app.core.config import settings
        if ollama_base_url is None:
            ollama_base_url = settings.ollama_base_url
        if ollama_chat_model is None:
            ollama_chat_model = settings.ollama_chat_model

    column_list = _build_column_list(sheets_with_cols)
    user_msg = _USER_TEMPLATE.format(
        taxonomy=_TAXONOMY_BLOCK,
        column_list=column_list,
    )

    try:
        raw_response = _call_ollama(ollama_base_url, ollama_chat_model, user_msg)
        label_map = _parse_response(raw_response)
    except Exception as exc:
        logger.warning("labeler: LLM call or parse failed (%s) — all columns → unknown", exc)
        return proposal

    return _apply_labels(proposal, label_map)


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------

def _build_column_list(sheets: list[SheetProposal]) -> str:
    """
    Build a compact column list for the LLM prompt, capped at _COLUMN_LIST_CAP chars.
    Only sheets with detected column_mappings are included.
    """
    parts: list[str] = []
    total_chars = 0

    for sp in sheets:
        lines = [f'Sheet "{sp.sheet_name}":']
        for cm in sp.column_mappings:
            header = cm.raw_header or "(no header)"
            lines.append(
                f'  col {cm.col_index}: header="{header}" (type={cm.inferred_type})'
            )
        block = "\n".join(lines)

        if total_chars + len(block) + 1 > _COLUMN_LIST_CAP:
            parts.append(f'  [remaining sheets omitted — pending review]')
            break

        parts.append(block)
        total_chars += len(block) + 1

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Ollama call — matches correction_store.py pattern exactly
# ---------------------------------------------------------------------------

def _call_ollama(base_url: str, model: str, user_msg: str) -> str:
    """Call qwen2.5:14b and return the raw response content string."""
    with httpx.Client(timeout=_LLM_TIMEOUT) as client:
        resp = client.post(
            f"{base_url.rstrip('/')}/api/chat",
            json={
                "model": model,
                "stream": False,
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
            },
        )
        resp.raise_for_status()

    content = resp.json()["message"]["content"].strip()

    # Strip markdown code fences if the model wraps the JSON (same fix as correction_store.py)
    if content.startswith("```"):
        parts = content.split("```")
        content = parts[1] if len(parts) > 1 else content
        if content.startswith("json"):
            content = content[4:]

    return content.strip()


# ---------------------------------------------------------------------------
# Response parsing — R-2: out-of-taxonomy labels → 'unknown', never raise
# ---------------------------------------------------------------------------

def _parse_response(raw: str) -> dict[str, dict[str, str]]:
    """
    Parse the LLM JSON response into {sheet_name: {col_index_str: label}}.

    Validates every label against _VALID_LABELS; replaces unknown ones with 'unknown'.
    Raises on JSON parse failure so the caller can fall back cleanly.
    """
    data = json.loads(raw)

    if not isinstance(data, dict):
        raise ValueError(f"Expected dict at top level, got {type(data).__name__}")

    result: dict[str, dict[str, str]] = {}
    for sheet_name, col_map in data.items():
        if not isinstance(col_map, dict):
            continue
        cleaned: dict[str, str] = {}
        for col_key, label in col_map.items():
            if not isinstance(label, str) or label not in _VALID_LABELS:
                logger.debug(
                    "labeler: out-of-taxonomy label %r for col %r in sheet %r → unknown",
                    label, col_key, sheet_name,
                )
                cleaned[str(col_key)] = "unknown"
            else:
                cleaned[str(col_key)] = label
        result[sheet_name] = cleaned

    return result


# ---------------------------------------------------------------------------
# Apply labels to a copy of the proposal
# ---------------------------------------------------------------------------

def _apply_labels(
    proposal: StructureProposal,
    label_map: dict[str, dict[str, str]],
) -> StructureProposal:
    """
    Return a new StructureProposal with ColumnMappings updated from label_map.
    Sheets or columns not present in label_map keep canonical_label='unknown'.
    """
    updated_sheets: list[SheetProposal] = []

    for sp in proposal.sheets:
        sheet_labels = label_map.get(sp.sheet_name, {})
        if not sheet_labels:
            updated_sheets.append(sp)
            continue

        new_mappings: list[ColumnMapping] = []
        for cm in sp.column_mappings:
            label_str = sheet_labels.get(str(cm.col_index), "unknown")
            # Safety net: coerce anything invalid back to 'unknown'
            if label_str not in _VALID_LABELS:
                label_str = "unknown"
            new_mappings.append(
                cm.model_copy(update={
                    "canonical_label": label_str,
                    "needs_review": label_str == "unknown",
                })
            )

        updated_sheets.append(
            sp.model_copy(update={"column_mappings": new_mappings})
        )

    return proposal.model_copy(update={"sheets": updated_sheets})
