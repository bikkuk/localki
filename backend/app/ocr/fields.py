"""Which number on this Beleg is the Rechnungsbetrag — decided by rule.

The model never chooses. This is the trust boundary 5.7 DATEV depends on: a
Konto or a BU-Schluessel derived from an invented total is worse than no
export at all. Every rule may return nothing, and nothing is the correct
answer whenever the label is absent — there is no positional guessing.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime

from app.ocr.document import OcrPage
from app.ocr.engine import OcrWord

logger = logging.getLogger(__name__)

FIELD_NAMES = (
    "rechnungsnummer", "belegdatum", "netto", "ust_satz", "ust_betrag", "brutto", "lieferant",
)

# German grammar only. 1.234,56 and 1234,56 parse; 1,234.56 does not, because
# a misparse that turns 1,234.56 into 1.23 is far worse than a miss.
_AMOUNT_RE = re.compile(r"^-?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2}$")
_DATE_RE = re.compile(r"^(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})$")
_PERCENT_RE = re.compile(r"^(\d{1,2})(?:,\d{1,2})?\s*%?$")
_INVOICE_NO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-/]{2,}$")

_LABELS = {
    "netto": ("netto", "zwischensumme", "nettobetrag", "summe netto"),
    "ust_betrag": ("ust", "mwst", "umsatzsteuer", "mehrwertsteuer"),
    "brutto": ("gesamtbetrag", "brutto", "rechnungsbetrag", "zahlbetrag", "gesamtsumme"),
    "rechnungsnummer": ("rechnungsnummer", "rechnungs-nr", "rechnung nr", "beleg-nr",
                        "belegnummer"),
    "belegdatum": ("belegdatum", "rechnungsdatum", "datum"),
}

# German VAT rates, historic ones included. Anything else adjacent to a USt
# label is not a rate, whatever it looks like.
_VAT_RATES = (0.0, 5.0, 7.0, 16.0, 19.0)

_TOLERANCE = 0.01


@dataclass(frozen=True)
class BelegField:
    name: str
    value_text: str
    value_num: float | None
    page_no: int
    bbox: tuple[float, float, float, float]
    confidence: float
    rule: str


def parse_german_amount(text: str) -> float | None:
    cleaned = (text or "").replace("€", "").replace("EUR", "").strip()
    if not _AMOUNT_RE.match(cleaned):
        return None
    return float(cleaned.replace(".", "").replace(",", "."))


def extract(pages: list[OcrPage]) -> list[BelegField]:
    found: list[BelegField] = []
    seen: set[str] = set()
    for page in pages:
        for field in _extract_page(page):
            if field.name in seen:
                continue
            seen.add(field.name)
            found.append(field)
    return found


def _extract_page(page: OcrPage) -> list[BelegField]:
    results: list[BelegField] = []
    words = page.words

    for name in ("netto", "ust_betrag", "brutto"):
        field = _amount_after_label(page, words, name)
        if field is not None:
            results.append(field)

    number = _token_after_label(page, words, "rechnungsnummer",
                                lambda t: bool(_INVOICE_NO_RE.match(t)))
    if number is not None:
        results.append(number)

    date = _token_after_label(page, words, "belegdatum", _valid_german_date)
    if date is not None:
        results.append(date)

    rate = _ust_rate(page, words)
    if rate is not None:
        results.append(rate)

    supplier = _supplier(page, words)
    if supplier is not None:
        results.append(supplier)

    return results


def _matches_label(text: str, needle: str) -> bool:
    """Short needles must start the word; a long one may sit inside it.

    'ust' as a substring matches 'August'. Requiring the token to BEGIN with a
    short needle keeps a date line from being read as a tax amount.
    """
    lowered = text.lower().strip(":.,")
    if len(needle) <= 4:
        return lowered.startswith(needle)
    return needle in lowered


def _label_hits(words: list[OcrWord], name: str) -> list[OcrWord]:
    needles = _LABELS[name]
    return [w for w in words if any(_matches_label(w.text, n) for n in needles)]


def _same_line_after(words: list[OcrWord], anchor: OcrWord) -> list[OcrWord]:
    """Words to the right of the anchor on the same VISUAL line, left to right.

    Deliberately geometric rather than Tesseract's line id. On a Beleg the
    label sits left and its amount right, with a wide gutter between them —
    and Tesseract splits exactly that layout into two different blocks, so
    'Zwischensumme netto:' and '2.350,00 €' carry different line ids despite
    sharing a line. Measured on the fixture 2026-07-31.
    """
    out = []
    anchor_height = anchor.y1 - anchor.y0
    for word in words:
        if word.x0 < anchor.x1:
            continue
        overlap = min(word.y1, anchor.y1) - max(word.y0, anchor.y0)
        shorter = min(word.y1 - word.y0, anchor_height)
        if shorter > 0 and overlap / shorter >= 0.5:
            out.append(word)
    return sorted(out, key=lambda w: w.x0)


def _amount_after_label(page: OcrPage, words: list[OcrWord], name: str) -> BelegField | None:
    """The nearest German amount to the right of the label, on the same line.

    Labels are scanned last-to-first: a Beleg that says Gesamtbetrag twice
    means the second one, and taking the first would be a silent error.
    """
    for anchor in reversed(_label_hits(words, name)):
        for candidate in _same_line_after(words, anchor):
            value = parse_german_amount(candidate.text)
            if value is None:
                continue
            return BelegField(
                name=name,
                value_text=candidate.text,
                value_num=value,
                page_no=page.page_no,
                bbox=(candidate.x0, candidate.y0, candidate.x1, candidate.y1),
                confidence=min(anchor.conf, candidate.conf),
                rule=f"label:{anchor.text.lower().strip(':.,')}+betrag-rechts",
            )
    return None


def _token_after_label(page: OcrPage, words: list[OcrWord], name: str,
                       accept) -> BelegField | None:
    for anchor in _label_hits(words, name):
        for candidate in _same_line_after(words, anchor):
            token = candidate.text.strip(":,")
            if not accept(token):
                continue
            return BelegField(
                name=name,
                value_text=token,
                value_num=None,
                page_no=page.page_no,
                bbox=(candidate.x0, candidate.y0, candidate.x1, candidate.y1),
                confidence=min(anchor.conf, candidate.conf),
                rule=f"label:{anchor.text.lower().strip(':.,')}+token-rechts",
            )
    return None


def _valid_german_date(token: str) -> bool:
    """A date that fails strptime is discarded, never repaired."""
    match = _DATE_RE.match(token)
    if not match:
        return False
    day, month, year = match.groups()
    year = year if len(year) == 4 else f"20{year}"
    try:
        datetime.strptime(f"{day}.{month}.{year}", "%d.%m.%Y")
    except ValueError:
        return False
    return True


def _ust_rate(page: OcrPage, words: list[OcrWord]) -> BelegField | None:
    """A percentage adjacent to a USt label. Nothing else counts as a rate."""
    for anchor in _label_hits(words, "ust_betrag"):
        line_words = sorted([w for w in words if w.line == anchor.line], key=lambda w: w.x0)
        for candidate in line_words:
            match = _PERCENT_RE.match(candidate.text.strip())
            if not match:
                continue
            rate = float(match.group(1))
            if rate not in _VAT_RATES:
                continue
            return BelegField(
                name="ust_satz",
                value_text=f"{match.group(1)} %",
                value_num=rate,
                page_no=page.page_no,
                bbox=(candidate.x0, candidate.y0, candidate.x1, candidate.y1),
                confidence=min(anchor.conf, candidate.conf),
                rule="label:ust+prozentsatz",
            )
    return None


def _supplier(page: OcrPage, words: list[OcrWord]) -> BelegField | None:
    """The tallest text line in the top fifth of page 1 — the letterhead."""
    if page.page_no != 1:
        return None
    band = [w for w in words if w.y1 <= page.height * 0.2]
    if not band:
        return None
    lines: dict[int, list[OcrWord]] = {}
    for word in band:
        lines.setdefault(word.line, []).append(word)
    best = max(lines.values(), key=lambda ws: max(w.y1 - w.y0 for w in ws))
    ordered = sorted(best, key=lambda w: w.x0)
    text = " ".join(w.text for w in ordered)
    if len(text) < 3:
        return None
    return BelegField(
        name="lieferant",
        value_text=text,
        value_num=None,
        page_no=page.page_no,
        bbox=(min(w.x0 for w in ordered), min(w.y0 for w in ordered),
              max(w.x1 for w in ordered), max(w.y1 for w in ordered)),
        confidence=min(w.conf for w in ordered),
        rule="briefkopf:groesste-zeile-oben",
    )


def totals_disagree(found: list[BelegField]) -> str:
    """Report the disagreement. Never pick a winner (spec §8)."""
    by_name = {f.name: f for f in found}
    netto = by_name.get("netto")
    ust = by_name.get("ust_betrag")
    brutto = by_name.get("brutto")
    if not (netto and ust and brutto):
        return ""
    if None in (netto.value_num, ust.value_num, brutto.value_num):
        return ""
    if abs(netto.value_num + ust.value_num - brutto.value_num) <= _TOLERANCE:
        return ""
    return (
        f"Die Betraege auf diesem Beleg gehen nicht auf: "
        f"{netto.value_text} netto + {ust.value_text} USt "
        f"ergibt nicht {brutto.value_text}. "
        f"Alle drei Werte stehen so auf dem Beleg — bitte pruefen Sie das Original."
    )
