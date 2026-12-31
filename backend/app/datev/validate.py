"""The last check before bytes reach her disk.

A DATEV import that bounces costs her an afternoon; one that imports WRONG
costs her a correction she may have to defend years later. So this refuses
rather than repairs — in particular an unencodable character is a refusal and
never a transliteration, because a silently de-umlauted Buchungstext is a wrong
entry in her books, not a cosmetic difference (spec 5.7a D9).

It validates the rendered bytes rather than the objects, deliberately: the
objects were already checked when they were built, and what actually reaches
DATEV is the file.
"""

from __future__ import annotations

import re

from app.datev.extf import (
    BELEGDATUM, BELEGFELD1, BUCHUNGSTEXT, BU_SCHLUESSEL, COLUMN_COUNT, ENCODING,
    FESTSCHREIBUNG, GEGENKONTO, HEADER_FIELDS, KONTO, SOLL_HABEN, UMSATZ,
)
from app.datev.profile import DatevProfile

# Transcribed from DATEV's official Formatbeschreibung (developer.datev.de,
# "DATEV-Format / Buchungsstapel", read 2026-08-01). Field numbers are DATEV's,
# one-based. Only the fields this app actually writes are listed — an empty
# column cannot violate a pattern.
#
# re.ASCII is deliberate: DATEV's \w excludes umlauts ("Andere Zeichen sind
# unzulaessig, insbesondere Leerzeichen, Umlaute, Punkt, Komma, Semikolon und
# Doppelpunkt"), while Python's default \w matches them. Without re.ASCII this
# module would pass a Belegfeld 1 that DATEV rejects.
_AMOUNT = re.compile(r"^(?!0{1,10},00)\d{1,10},\d{2}$")            # #1
_SOLL_HABEN = re.compile(r'^"(S|H)"$')                             # #2
_KONTO = re.compile(r"^(?!0{1,9}$)\d{1,9}$")                       # #7, #8
_BELEGFELD1 = re.compile(r'^"[\w$&%*+\-/]{0,36}"$', re.ASCII)      # #11
_BUCHUNGSTEXT = re.compile(r'^".{0,60}"$', re.DOTALL)              # #14
_FESTSCHREIBUNG = re.compile(r"^(0|1)$")                           # #114
_TTMM = re.compile(r"^(0[1-9]|[12]\d|3[01])(0[1-9]|1[0-2])$")      # #10, stricter

# SETTLED 2026-08-01 by DATEV's own Pruefprogramm. Its machine-readable format
# definition (Formate/Format_Buchungsstapel.xml) gives this field Length=4 and
# Necessary=0 — a maximum of four, not exactly four — and DATEV's own
# Musterdatei ships rows with an empty "". The web page's ^(["]\d{4}["])$ is a
# length bound, not a fixed width. 1-4 digits, and empty, are all correct.
_BU_SCHLUESSEL = re.compile(r'^"\d{1,4}"$')                        # #9

# A Personenkonto is one digit longer than the Sachkontenlaenge in DATEV, so
# the ceiling is length+1 rather than length.
_PERSONENKONTO_EXTRA = 1


class ExportRefused(RuntimeError):
    """The file we built is not one DATEV would accept. Nothing is written."""


def check_encodable(texts: list[str]) -> None:
    """Called BEFORE rendering, so the refusal can name the offending text."""
    for text in texts:
        try:
            str(text).encode(ENCODING)
        except UnicodeEncodeError as exc:
            bad = str(text)[exc.start:exc.end]
            raise ExportRefused(
                f"Das Zeichen „{bad}“ in „{text}“ ist im DATEV-Format "
                f"(Windows-1252) nicht darstellbar. Der Export wird abgebrochen — "
                f"der Text wird NICHT stillschweigend ersetzt, weil ein "
                f"veränderter Buchungstext eine falsche Buchung ist."
            ) from exc


def check(raw: bytes, profile: DatevProfile) -> None:
    try:
        text = raw.decode(ENCODING)
    except UnicodeDecodeError as exc:
        raise ExportRefused(
            "Die erzeugte Datei ist nicht Windows-1252 kodiert."
        ) from exc

    lines = [line for line in text.split("\r\n") if line]
    if len(lines) < 2:
        raise ExportRefused("Der Buchungsstapel hat keinen vollständigen Kopf.")

    # Splitting on CRLF alone cannot see a LONE \r or \n — it stays inside a
    # line, so the column count still comes out right and the row passes every
    # check below while DATEV reads it as two truncated records. Checked here,
    # on the bytes, rather than trusted from the renderer.
    for nummer, line in enumerate(lines, start=1):
        if "\r" in line or "\n" in line:
            raise ExportRefused(
                f"Zeile {nummer} enthält einen Zeilenumbruch innerhalb eines "
                f"Feldes. DATEV würde daraus zwei unvollständige Buchungen "
                f"lesen. Der Export wird abgebrochen."
            )

    kopf = lines[0].split(";")
    if len(kopf) != HEADER_FIELDS:
        raise ExportRefused(
            f"Die Kopfzeile hat {len(kopf)} statt {HEADER_FIELDS} Felder."
        )
    if len(lines[1].split(";")) != COLUMN_COUNT:
        raise ExportRefused(
            f"Die Spaltenüberschrift hat {len(lines[1].split(';'))} statt "
            f"{COLUMN_COUNT} Spalten."
        )
    if len(lines) == 2:
        raise ExportRefused("Der Buchungsstapel enthält keine einzige Buchung.")

    grenze = profile.sachkontenlaenge + _PERSONENKONTO_EXTRA
    for nummer, line in enumerate(lines[2:], start=3):
        cells = line.split(";")
        if len(cells) != COLUMN_COUNT:
            raise ExportRefused(
                f"Zeile {nummer} hat {len(cells)} statt {COLUMN_COUNT} Spalten."
            )
        if not _AMOUNT.match(cells[UMSATZ]):
            raise ExportRefused(
                f"Zeile {nummer}: „{cells[UMSATZ]}“ ist kein DATEV-Betrag "
                f"(erwartet 1234,56 — Komma, zwei Stellen, kein Vorzeichen, "
                f"höchstens zehn Vorkommastellen, nicht 0,00)."
            )
        if not _SOLL_HABEN.match(cells[SOLL_HABEN]):
            raise ExportRefused(
                f"Zeile {nummer}: Soll/Haben ist weder S noch H."
            )
        for position, label in ((KONTO, "Konto"), (GEGENKONTO, "Gegenkonto")):
            konto = cells[position]
            if not _KONTO.match(konto):
                raise ExportRefused(
                    f"Zeile {nummer}: {label} „{konto}“ ist keine gültige "
                    f"Kontonummer (nur Ziffern, höchstens neun, nicht nur Nullen)."
                )
            if len(konto) > grenze:
                raise ExportRefused(
                    f"Zeile {nummer}: {label} „{konto}“ überschreitet die "
                    f"Sachkontenlänge {profile.sachkontenlaenge} dieses Mandanten."
                )
        if cells[BU_SCHLUESSEL] and not _BU_SCHLUESSEL.match(cells[BU_SCHLUESSEL]):
            raise ExportRefused(
                f"Zeile {nummer}: BU-Schlüssel {cells[BU_SCHLUESSEL]} ist keine "
                f"ein- bis vierstellige Ziffernfolge."
            )
        if not _TTMM.match(cells[BELEGDATUM]):
            raise ExportRefused(
                f"Zeile {nummer}: Belegdatum „{cells[BELEGDATUM]}“ ist kein TTMM."
            )
        if not _BELEGFELD1.match(cells[BELEGFELD1]):
            raise ExportRefused(
                f"Zeile {nummer}: Belegfeld 1 {cells[BELEGFELD1]} enthält ein im "
                f"DATEV-Format unzulässiges Zeichen oder ist länger als 36 Zeichen. "
                f"Erlaubt sind Buchstaben ohne Umlaute, Ziffern, _ und $ & % * + - /"
            )
        if not _BUCHUNGSTEXT.match(cells[BUCHUNGSTEXT]):
            raise ExportRefused(
                f"Zeile {nummer}: Der Buchungstext ist länger als die zulässigen "
                f"60 Zeichen."
            )
        # #114: empty means "wird automatisch festgeschrieben" (D7). This is the
        # product's approval gate, so it is checked in the bytes, not assumed.
        if not _FESTSCHREIBUNG.match(cells[FESTSCHREIBUNG]):
            raise ExportRefused(
                f"Zeile {nummer}: Das Feld Festschreibung ist leer. Leer bedeutet "
                f"im DATEV-Format „wird automatisch festgeschrieben“ — dann "
                f"entfällt Ihre Prüfung vor der Festschreibung."
            )
