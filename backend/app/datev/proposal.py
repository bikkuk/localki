"""A Beleg becomes a booking only when nothing had to be guessed.

Three lookups have to come back EINDEUTIG — Konto, Gegenkonto and
BU-Schluessel. Anything else and the booking does not enter the file; it enters
the report with the reason in the user's language (spec 5.7a D3).

There is deliberately no fallback Sammelkonto. A default account is an invented
account with a friendlier name, and 5.5 already measured what "close enough"
costs on this data: a vendor's own G.m.b.H. spelling scores 0.8922 against
itself and a direct competitor scores 0.8263, so there is no threshold that
separates them.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.datev.buchung import Belegart, Buchung, Feld, HABEN, Provenienz, SOLL
from app.datev.profile import DatevProfile
from app.learn import patterns

logger = logging.getLogger(__name__)

# The three scopes a DATEV row cannot be built without, in the order they are
# asked. All three must say EINDEUTIG (D4).
PFLICHT_SCOPES = ("buchung.konto", "buchung.gegenkonto", "buchung.bu_schluessel")

_SCOPE_LABELS_DE = {
    "buchung.konto": "Konto",
    "buchung.gegenkonto": "Gegenkonto",
    "buchung.bu_schluessel": "BU-Schlüssel",
}

# Official Formatbeschreibung, field #11 Belegfeld 1: letters, digits, _ and
# $ & % * + - / only, at most 36. Spaces, umlauts, dots, commas, semicolons and
# colons are explicitly unzulaessig. ``re.ASCII`` because Python's \w would
# otherwise admit the umlauts DATEV names as forbidden.
# Empty is allowed: DATEV's own format definition marks this field
# ``Necessary=0`` and its Musterdatei ships rows with an empty "". Refusing a
# Beleg merely because OCR read no invoice number would drop bookings DATEV
# would have accepted.
BELEGFELD1_MAX = 36
_BELEGFELD1_OK = re.compile(r"^[\w$&%*+\-/]{0,36}$", re.ASCII)

# Official field #14: 0-60 characters.
BUCHUNGSTEXT_MAX = 60

# CR, LF and TAB end or shift a record in a semicolon-delimited file. Collapsed
# to a space and NAMED, never dropped silently.
_STEUERZEICHEN = re.compile(r"[\r\n\t]+")


@dataclass(frozen=True)
class Beleg:
    """What 5.3 recognised on one document. Any field may be missing."""

    document_id: str
    lieferant: str
    brutto: Decimal | None
    belegdatum: str            # TT.MM.JJJJ, as OCR read it
    rechnungsnummer: str


@dataclass(frozen=True)
class Ausschluss:
    document_id: str
    lieferant: str
    grund_de: str


@dataclass(frozen=True)
class Vorschlagsergebnis:
    buchungen: tuple[Buchung, ...]
    ausschluesse: tuple[Ausschluss, ...]
    # Things that were changed rather than refused — only ever a shortened
    # label, never a figure, a Konto or a Belegnummer. Named in the report so
    # a change she did not make never happens silently.
    hinweise: tuple[str, ...] = ()


def wirtschaftsjahr(profile: DatevProfile) -> tuple[date, date]:
    """[Beginn, Beginn+1 Jahr) — the half-open window a Belegdatum must fall in."""
    start = datetime.strptime(profile.wirtschaftsjahr_beginn, "%Y%m%d").date()
    try:
        end = start.replace(year=start.year + 1)
    except ValueError:                      # 29.02 start, next year is not a leap year
        end = start.replace(year=start.year + 1, day=28)
    return start, end


def _parse_datum(text: str) -> date | None:
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(text).strip(), fmt).date()
        except (ValueError, AttributeError, TypeError):
            continue
    return None


def _feld_from_lookup(project_id: str, scope: str, lieferant: str):
    """Returns ``(Feld, None)`` or ``(None, reason_de)``. Never ``(None, None)``."""
    result = patterns.lookup(project_id, scope, lieferant)
    label = _SCOPE_LABELS_DE.get(scope, scope)
    if result.outcome == patterns.EINDEUTIG and result.pattern is not None:
        return Feld(value=result.pattern.value, provenienz=Provenienz.MUSTER,
                    anzahl=result.pattern.n), None
    # UNEINDEUTIG already names both competing values in text_de, which is the
    # whole point of 5.5's "a count and a competitor, never a score".
    return None, f"{label} — {result.text_de}"


def propose(project_id: str, profile: DatevProfile, belegart: str,
            belege: list[Beleg], von: str, bis: str) -> Vorschlagsergebnis:
    if belegart not in Belegart.ALL:
        raise ValueError(f"Unbekannte Belegart: {belegart!r}")

    # D6: the direction follows by rule from HER choice of Belegart. A human
    # input plus a deterministic rule — there is no model in this path.
    richtung = SOLL if belegart == Belegart.EINGANG else HABEN
    wj_start, wj_end = wirtschaftsjahr(profile)
    # ``von``/``bis`` are REQUIRED rather than optional: they are written into
    # header fields 15/16 as the period this Stapel covers, so a booking
    # outside them makes the file contradict its own header. There is no
    # sensible default that keeps those two in step.
    zeit_von, zeit_bis = _zeitraum(von, bis)

    buchungen: list[Buchung] = []
    ausschluesse: list[Ausschluss] = []
    hinweise: list[str] = []

    for beleg in belege:
        grund = _pruefe(project_id, beleg, wj_start, wj_end, zeit_von, zeit_bis)
        if grund is not None:
            ausschluesse.append(Ausschluss(beleg.document_id, beleg.lieferant, grund))
            continue

        felder = {}
        fehler = None
        for scope in PFLICHT_SCOPES:
            feld, meldung = _feld_from_lookup(project_id, scope, beleg.lieferant)
            if feld is None:
                fehler = meldung
                break
            felder[scope] = feld
        if fehler is not None:
            ausschluesse.append(Ausschluss(beleg.document_id, beleg.lieferant, fehler))
            continue

        # The Belegnummer is DATEV's key for clearing offene Posten, so a
        # character it forbids cannot be stripped out — that would silently
        # change the key she matches payments on. It is an exclusion.
        if not _BELEGFELD1_OK.match(str(beleg.rechnungsnummer or "")):
            ausschluesse.append(Ausschluss(
                beleg.document_id, beleg.lieferant,
                f"Belegfeld 1 — „{beleg.rechnungsnummer}“ ist als DATEV-Belegnummer "
                f"nicht zulässig. Erlaubt sind höchstens {BELEGFELD1_MAX} Zeichen "
                f"aus Buchstaben ohne Umlaute, Ziffern, _ und $ & % * + - / — "
                f"insbesondere kein Leerzeichen und kein Punkt. Die Nummer wird "
                f"NICHT gekürzt, weil DATEV damit offene Posten ausgleicht."))
            continue

        # A label may be shortened where a key may not — but it is named.
        # Same for a line break OCR read off a two-line letterhead: left in, it
        # ends the physical record and DATEV reads two truncated bookings. The
        # LOOKUP key above keeps the original text, because that is what was
        # learned; only the label written to the file is collapsed.
        buchungstext = beleg.lieferant
        entwirrt = _STEUERZEICHEN.sub(" ", buchungstext)
        if entwirrt != buchungstext:
            hinweise.append(
                f"{beleg.document_id}: Im Buchungstext „{buchungstext.strip()}“ "
                f"wurde ein Zeilenumbruch durch ein Leerzeichen ersetzt. Ohne "
                f"das läse DATEV zwei unvollständige Buchungen.")
            buchungstext = entwirrt
        if len(buchungstext) > BUCHUNGSTEXT_MAX:
            hinweise.append(
                f"{beleg.document_id}: Der Buchungstext „{buchungstext}“ wurde auf "
                f"die im DATEV-Format zulässigen {BUCHUNGSTEXT_MAX} Zeichen gekürzt.")
            buchungstext = buchungstext[:BUCHUNGSTEXT_MAX]

        datum = _parse_datum(beleg.belegdatum)
        buchungen.append(Buchung(
            umsatz=Decimal(beleg.brutto),
            soll_haben=richtung,
            konto=felder["buchung.konto"],
            gegenkonto=felder["buchung.gegenkonto"],
            bu_schluessel=felder["buchung.bu_schluessel"],
            belegdatum=datum.strftime("%d%m"),
            belegfeld1=beleg.rechnungsnummer,
            buchungstext=buchungstext,
            belegart=belegart,
        ))

    return Vorschlagsergebnis(tuple(buchungen), tuple(ausschluesse), tuple(hinweise))


def _zeitraum(von: str, bis: str) -> tuple[date, date]:
    """The requested export window, both bounds INCLUSIVE as she reads them."""
    try:
        start = datetime.strptime(von, "%Y%m%d").date()
        end = datetime.strptime(bis, "%Y%m%d").date()
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Zeitraum {von!r}-{bis!r} ist kein JJJJMMTT") from exc
    if end < start:
        raise ValueError(f"Zeitraum endet vor seinem Beginn: {von} - {bis}")
    return start, end


def _pruefe(project_id: str, beleg: Beleg, wj_start: date, wj_end: date,
            zeit_von: date, zeit_bis: date) -> str | None:
    """The document-side reasons a Beleg cannot become a row. None means fine."""
    if not str(beleg.lieferant or "").strip():
        return ("Lieferant — auf diesem Beleg nicht erkannt. Ohne Lieferant gibt "
                "es nichts nachzuschlagen.")
    if beleg.brutto is None:
        return ("Betrag — nicht als geprüfte Größe erkannt. Ein nicht erkannter "
                "Betrag wird nicht exportiert.")
    if Decimal(beleg.brutto) <= 0:
        return (f"Betrag — „{beleg.brutto}“ ist kein positiver Rechnungsbetrag.")
    datum = _parse_datum(beleg.belegdatum)
    if datum is None:
        return f"Belegdatum — „{beleg.belegdatum}“ wurde nicht erkannt."
    if not (wj_start <= datum < wj_end):
        return (f"Belegdatum {datum.strftime('%d.%m.%Y')} liegt außerhalb des "
                f"Wirtschaftsjahres ({wj_start.strftime('%d.%m.%Y')} bis "
                f"{(wj_end - timedelta(days=1)).strftime('%d.%m.%Y')}).")
    # The narrower of the two, and the one the file's own header declares.
    return _zeitraum_grund(datum, zeit_von, zeit_bis)


def _zeitraum_grund(datum: date, zeit_von: date, zeit_bis: date) -> str | None:
    if zeit_von <= datum <= zeit_bis:
        return None
    return (f"Belegdatum {datum.strftime('%d.%m.%Y')} liegt außerhalb des "
            f"angeforderten Zeitraums ({zeit_von.strftime('%d.%m.%Y')} bis "
            f"{zeit_bis.strftime('%d.%m.%Y')}) dieses Buchungsstapels.")


def pruefe_zeitraum(beleg: Beleg, von: str, bis: str) -> str | None:
    """The period check ALONE — the one document rule needing no profile.

    The review screen is where she fills the profile in, so it has to be able
    to show her why a Beleg would drop out before one exists. Everything else
    in ``_pruefe`` depends on the Wirtschaftsjahr and stays there; this shares
    the message rather than restating it, so the screen and the export can
    never disagree about the same Beleg.
    """
    datum = _parse_datum(beleg.belegdatum)
    if datum is None:
        return None
    return _zeitraum_grund(datum, *_zeitraum(von, bis))
