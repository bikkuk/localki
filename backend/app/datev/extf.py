"""The bytes DATEV accepts — pinned to DATEV's own published Musterdatei.

CRLF, 31 header fields, 125 columns, COMMA decimal separator. The 125 column
names live in ``columns_v700.txt`` beside this module, copied byte for byte
from DATEV's `EXTF_Buchungsstapel.csv` (developer.datev.de -> DATEV-Format ->
Musterdaten, public, downloaded 2026-08-01). That file is vendored in the
tests, and a test asserts our column row IS its column row.

**Encoding is a decision, not a measurement.** An earlier version of this
module claimed a real EXTF file "does not decode as UTF-8 at all" — true of the
third-party example it was written against, false of DATEV's own sample, which
is UTF-8 without a BOM. cp1252 is written because DATEV's Zeichensatz page
names CP1252 the default, admits Unicode only when a BOM is supplied, and
states that the KrStaPv import app supports no Unicode at all. Every character
in the pinned column row is representable in cp1252.
"""

from __future__ import annotations

from pathlib import Path

from app.datev.buchung import Belegart, Buchung
from app.datev.profile import DatevProfile

ENCODING = "cp1252"
NEWLINE = "\r\n"
HEADER_FIELDS = 31
FORMAT_VERSION = "700"
DATENKATEGORIE = "21"          # Buchungsstapel
FORMATNAME = "Buchungsstapel"
FORMATVERSION = "13"
ERZEUGER = "LocalKI"

COLUMNS_FILE = Path(__file__).with_name("columns_v700.txt")
COLUMNS: tuple[str, ...] = tuple(
    COLUMNS_FILE.read_text(encoding=ENCODING).strip().split(";")
)
COLUMN_COUNT = len(COLUMNS)

# Zero-based positions, named so no reader ever has to count semicolons.
# (DATEV numbers these from 1; subtract one. #114 Festschreibung -> index 113.)
UMSATZ, SOLL_HABEN = 0, 1
KONTO, GEGENKONTO, BU_SCHLUESSEL = 6, 7, 8
BELEGDATUM, BELEGFELD1 = 9, 10
BUCHUNGSTEXT = 13
FESTSCHREIBUNG = 113

# Official limit on #14 Buchungstext: 0-60 characters.
BUCHUNGSTEXT_MAX = 60

# Header positions, same reasoning.
H_BERATERNUMMER, H_MANDANTENNUMMER = 10, 11
H_WJ_BEGINN, H_SACHKONTENLAENGE = 12, 13
H_VON, H_BIS, H_BEZEICHNUNG = 14, 15, 16
H_BUCHUNGSTYP, H_FESTSCHREIBUNG, H_WAEHRUNG = 18, 20, 21


def _q(value: str) -> str:
    """DATEV quotes text and leaves numerics bare (spec §2).

    An embedded quote becomes an apostrophe rather than an escape: a stray
    quote in a Buchungstext would shift every following column by one, and a
    shifted column is a booking against the wrong Konto.

    A CR or LF is the same defect one level up — it ends the physical record,
    so DATEV reads two incomplete ones. It arrives the same way a stray quote
    does, from OCR reading a two-line supplier name off a letterhead, so it is
    neutralised here unconditionally. ``proposal`` names the change in her
    report; this line is the guarantee that it can never reach the bytes.
    """
    text = str(value)
    for steuerzeichen in ("\r\n", "\r", "\n"):
        text = text.replace(steuerzeichen, " ")
    return '"' + text.replace('"', "'").replace(";", ",") + '"'


def build_header(profile: DatevProfile, belegart: str, von: str, bis: str,
                 bezeichnung: str, erzeugt_am: str) -> list[str]:
    fields = [""] * HEADER_FIELDS
    fields[0] = _q("EXTF")
    fields[1] = FORMAT_VERSION
    fields[2] = DATENKATEGORIE
    fields[3] = _q(FORMATNAME)
    fields[4] = FORMATVERSION
    fields[5] = erzeugt_am
    fields[7] = _q(ERZEUGER)
    fields[8] = _q(ERZEUGER)
    fields[H_BERATERNUMMER] = profile.beraternummer
    fields[H_MANDANTENNUMMER] = profile.mandantennummer
    fields[H_WJ_BEGINN] = profile.wirtschaftsjahr_beginn
    fields[H_SACHKONTENLAENGE] = str(profile.sachkontenlaenge)
    fields[H_VON] = von
    fields[H_BIS] = bis
    fields[H_BEZEICHNUNG] = _q(bezeichnung)
    fields[H_BUCHUNGSTYP] = "1" if belegart == Belegart.EINGANG else "2"
    # D7: never festgeschrieben. DATEV's own review before Festschreibung IS
    # the human approval gate this product claims, and a pre-committed batch
    # would quietly remove it. Not a parameter, not a setting.
    fields[H_FESTSCHREIBUNG] = "0"
    fields[H_WAEHRUNG] = _q(profile.waehrung)
    return fields


def build_row(buchung: Buchung) -> list[str]:
    row = [""] * COLUMN_COUNT
    row[UMSATZ] = buchung.umsatz_de
    row[SOLL_HABEN] = _q(buchung.soll_haben)
    row[KONTO] = buchung.konto.value
    row[GEGENKONTO] = buchung.gegenkonto.value
    row[BU_SCHLUESSEL] = _q(buchung.bu_schluessel.value)
    row[BELEGDATUM] = buchung.belegdatum
    row[BELEGFELD1] = _q(buchung.belegfeld1)
    row[BUCHUNGSTEXT] = _q(buchung.buchungstext)
    # ⚠ #114 must be written EXPLICITLY. The official Formatbeschreibung says
    # of this field: "leer = nicht definiert; wird automatisch festgeschrieben".
    # Leaving it empty would therefore hand her a stapel DATEV festschreibt on
    # import — which silently removes the review step that IS this product's
    # approval gate (D7). The header field alone is not enough.
    row[FESTSCHREIBUNG] = "0"
    return row


def render(profile: DatevProfile, belegart: str, von: str, bis: str,
           buchungen: list[Buchung], erzeugt_am: str,
           bezeichnung: str = "LocalKI-Buchungsstapel") -> bytes:
    lines = [
        ";".join(build_header(profile, belegart, von, bis, bezeichnung, erzeugt_am)),
        ";".join(COLUMNS),
    ]
    lines.extend(";".join(build_row(buchung)) for buchung in buchungen)
    return (NEWLINE.join(lines) + NEWLINE).encode(ENCODING)
