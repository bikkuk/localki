"""Which Belege go into an export — read from what 5.3 already recognised.

The only module here that touches the OCR store, kept apart from ``export.py``
so the orchestration stays testable with hand-built Belege.

Two rules it enforces, both borrowed rather than invented:

* the **same confidence floor** ``documents.beleg_fields`` uses. Below it that
  tool registers no fact at all, so a figure below the floor has never been
  speakable — it must not become exportable either (5.3 §6).
* the amount is parsed as ``Decimal`` straight from the recognised text. The
  stored ``value_num`` is a float, and a float is exactly what 5.7a D8 forbids
  from touching money.
"""

from __future__ import annotations

import logging
import re
from decimal import Decimal, InvalidOperation

from app.core.config import settings
from app.datev.proposal import Beleg
from app.ocr import store as ocr_store

logger = logging.getLogger(__name__)

# German grammar only, matching app/ocr/fields.py: 1.234,56 and 1234,56 parse;
# 1,234.56 does not, because misreading it as 1,23 is far worse than a miss.
_AMOUNT = re.compile(r"^-?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2}$")


def parse_amount(text: str) -> Decimal | None:
    cleaned = (text or "").replace("€", "").replace("EUR", "").strip()
    if not _AMOUNT.match(cleaned):
        return None
    try:
        return Decimal(cleaned.replace(".", "").replace(",", "."))
    except InvalidOperation:
        return None


def _trusted(rows: list[dict]) -> dict[str, dict]:
    """Name -> row, keeping only what cleared the confidence floor."""
    floor = float(settings.ocr_min_confidence)
    return {
        row["name"]: row for row in rows
        if float(row.get("confidence") or 0.0) >= floor
    }


def collect_belege(project_id: str, von: str, bis: str) -> list[Beleg]:
    """Every stored document as a Beleg. The period filter is proposal's job.

    Deliberately no filtering here beyond the trust floor: a Beleg outside the
    Wirtschaftsjahr has to reach ``propose`` so it can be REPORTED as excluded
    rather than silently never considered.
    """
    belege: list[Beleg] = []
    for document_id in ocr_store.list_documents(project_id):
        rows = _trusted(ocr_store.read_fields(project_id, document_id))
        brutto_row = rows.get("brutto")
        belege.append(Beleg(
            document_id=document_id,
            lieferant=(rows.get("lieferant") or {}).get("value_text", "") or "",
            brutto=parse_amount(brutto_row["value_text"]) if brutto_row else None,
            belegdatum=(rows.get("belegdatum") or {}).get("value_text", "") or "",
            rechnungsnummer=(rows.get("rechnungsnummer") or {}).get("value_text", "") or "",
        ))
    return belege
