"""The file DATEV actually accepts: 31/125 fields, cp1252, CRLF, comma decimals."""
import unittest
from decimal import Decimal
from pathlib import Path

from app.datev import extf
from app.datev.buchung import Belegart, Buchung, Feld, Provenienz, SOLL
from app.datev.profile import DatevProfile

# An INDEPENDENT copy, taken from a real EXTF file on 2026-08-01. The point of
# this test is that it was not produced by the code under test.
FIXTURE = Path(__file__).parent / "fixtures" / "datev_header_v700.txt"

PROFILE = DatevProfile(
    project_id="muster-gmbh", beraternummer="1001", mandantennummer="456",
    wirtschaftsjahr_beginn="20260101", sachkontenlaenge=4,
    kontenrahmen="SKR03", waehrung="EUR",
)


def buchung(**over):
    fields = dict(
        umsatz=Decimal("24.95"), soll_haben=SOLL,
        konto=Feld("1200", Provenienz.MUSTER, 40),
        gegenkonto=Feld("4940", Provenienz.MUSTER, 40),
        bu_schluessel=Feld("8", Provenienz.MUSTER, 40),
        belegdatum="2102", belegfeld1="RE-2026-0001",
        buchungstext="Fachbuch für Controlling", belegart=Belegart.EINGANG,
    )
    fields.update(over)
    return Buchung(**fields)


class _ExtfCase(unittest.TestCase):
    def render(self, *buchungen, belegart=Belegart.EINGANG):
        return extf.render(PROFILE, belegart, "20260201", "20260228",
                           list(buchungen) or [buchung()],
                           erzeugt_am="20260801120000000")

    def lines(self, *buchungen, **kw):
        return self.render(*buchungen, **kw).decode("cp1252").strip().split("\r\n")


class TestTheHeader(_ExtfCase):
    @unittest.skipUnless(FIXTURE.exists(), "DATEV's sample files are not shipped here; see the README")
    def test_the_column_header_is_byte_identical_to_the_independent_fixture(self):
        self.assertEqual(FIXTURE.read_text(encoding="cp1252").strip(), self.lines()[1])

    def test_the_column_names_use_datevs_own_spelling(self):
        """A HYPHEN, not an en dash.

        An earlier version of this test asserted an en dash, transcribed from a
        third-party example file. DATEV's own Musterdatei uses a plain hyphen,
        and 81 of the 125 labels differed between the two. The fixture is now
        DATEV's, byte for byte.
        """
        self.assertIn("Beleginfo - Art 1", extf.COLUMNS)
        self.assertIn("Basis-Umsatz", extf.COLUMNS)
        self.assertNotIn("Beleginfo – Art 1", extf.COLUMNS)

    def test_there_are_exactly_125_columns_and_31_header_fields(self):
        lines = self.lines()
        self.assertEqual(31, len(lines[0].split(";")))
        self.assertEqual(125, len(lines[1].split(";")))
        self.assertEqual(125, len(lines[2].split(";")))

    def test_festschreibung_is_zero_in_every_header_it_ever_writes(self):
        for belegart in (Belegart.EINGANG, Belegart.AUSGANG):
            self.assertEqual("0", self.lines(belegart=belegart)[0].split(";")[20])

    def test_the_header_carries_her_own_identity_from_the_profile(self):
        head = self.lines()[0].split(";")
        self.assertEqual('"EXTF"', head[0])
        self.assertEqual("700", head[1])
        self.assertEqual('"Buchungsstapel"', head[3])
        self.assertEqual("1001", head[10])
        self.assertEqual("456", head[11])
        self.assertEqual("20260101", head[12])
        self.assertEqual("4", head[13])
        self.assertEqual("20260201", head[14])
        self.assertEqual("20260228", head[15])
        self.assertEqual('"EUR"', head[21])


class TestTheBytes(_ExtfCase):
    def test_we_write_cp1252_because_it_is_the_documented_default(self):
        """A choice with a reason, not a measurement.

        An earlier version of this test justified cp1252 by claiming a real
        EXTF file "does not decode as UTF-8 at all". That was true of the
        third-party example it was written against and is NOT true of DATEV's
        own Musterdatei, which is UTF-8. The actual reason stands on DATEV's
        Zeichensatz page: CP1252 is the default, Unicode is read only when a
        BOM is supplied, and the KrStaPv import app supports no Unicode at all.
        """
        raw = self.render()
        self.assertIn(b"\xfc", raw)                       # ü as one cp1252 byte
        self.assertNotIn("für".encode("utf-8"), raw)

    def test_line_endings_are_crlf(self):
        self.assertIn(b"\r\n", self.render())
        self.assertNotIn(b"\n\n", self.render())

    def test_the_file_ends_with_a_line_break(self):
        self.assertTrue(self.render().endswith(b"\r\n"))


class TestTheRow(_ExtfCase):
    def test_the_amount_uses_a_comma_and_never_a_point(self):
        row = self.lines()[2].split(";")
        self.assertEqual("24,95", row[0])
        self.assertEqual('"S"', row[1])

    def test_a_whole_euro_amount_still_carries_two_places(self):
        row = self.lines(buchung(umsatz=Decimal("5950")))[2].split(";")
        self.assertEqual("5950,00", row[0])

    def test_konto_and_gegenkonto_are_bare_and_text_is_quoted(self):
        row = self.lines()[2].split(";")
        self.assertEqual("1200", row[6])
        self.assertEqual("4940", row[7])
        self.assertEqual('"8"', row[8])
        self.assertEqual("2102", row[9])
        self.assertEqual('"RE-2026-0001"', row[10])
        self.assertEqual('"Fachbuch für Controlling"', row[13])

    def test_a_semicolon_in_a_buchungstext_cannot_shift_the_columns(self):
        lines = self.lines(buchung(buchungstext="Beratung; Februar"))
        self.assertEqual(125, len(lines[2].split(";")))

    def test_a_quote_in_a_buchungstext_cannot_shift_the_columns(self):
        lines = self.lines(buchung(buchungstext='Miete "Halle 2"'))
        self.assertEqual(125, len(lines[2].split(";")))

    def test_several_bookings_become_several_rows(self):
        lines = self.lines(buchung(), buchung(belegfeld1="RE-2"))
        self.assertEqual(4, len(lines))


class TestTheOfficialFormatbeschreibung(_ExtfCase):
    """Checked against developer.datev.de's own field table, read 2026-08-01."""

    def test_festschreibung_is_written_explicitly_in_every_row(self):
        """#114: empty means "wird AUTOMATISCH festgeschrieben".

        That would remove the review step before Festschreibung, which is the
        approval gate this whole product claims. The header field alone does
        not cover it — the row field has its own default and it is the wrong one.
        """
        for row in self.lines(buchung(), buchung(belegfeld1="RE-2"))[2:]:
            self.assertEqual("0", row.split(";")[extf.FESTSCHREIBUNG])

    def test_the_row_field_number_matches_datevs_own_numbering(self):
        """DATEV counts from 1, so #114 is index 113. Off by one = wrong field."""
        self.assertEqual(113, extf.FESTSCHREIBUNG)
        self.assertEqual("Festschreibung", extf.COLUMNS[extf.FESTSCHREIBUNG])

    def test_the_named_indices_all_land_on_the_column_datev_names(self):
        expected = {
            extf.UMSATZ: "Umsatz (ohne Soll/Haben-Kz)",
            extf.SOLL_HABEN: "Soll/Haben-Kennzeichen",
            # The CSV label row says "Konto"; the Pruefprogramm's own XML calls
            # the same field "Kontonummer". The file is what DATEV imports, so
            # the file wins.
            extf.KONTO: "Konto",
            extf.GEGENKONTO: "Gegenkonto (ohne BU-Schlüssel)",
            extf.BU_SCHLUESSEL: "BU-Schlüssel",
            extf.BELEGDATUM: "Belegdatum",
            extf.BELEGFELD1: "Belegfeld 1",
            extf.BUCHUNGSTEXT: "Buchungstext",
        }
        for index, name in expected.items():
            self.assertEqual(name, extf.COLUMNS[index])


@unittest.skipUnless((FIXTURE.parent / "datev_official_EXTF_Buchungsstapel.csv").exists(), "DATEV's sample files are not shipped here; see the README")
class TestAgainstDatevsOwnMusterdatei(_ExtfCase):
    """Pinned against DATEV's published EXTF_Buchungsstapel.csv, not a copy of it.

    Vendored at fixtures/datev_official_EXTF_Buchungsstapel.csv from
    developer.datev.de → DATEV-Format → Musterdaten (public, no login),
    downloaded 2026-08-01.
    """

    OFFICIAL = Path(__file__).parent / "fixtures" / "datev_official_EXTF_Buchungsstapel.csv"

    def official_lines(self):
        # DATEV ships this one as UTF-8; see the encoding note below.
        return self.OFFICIAL.read_bytes().decode("utf-8").strip().split("\r\n")

    def test_our_column_row_is_datevs_column_row(self):
        self.assertEqual(self.official_lines()[1], ";".join(extf.COLUMNS))

    def test_datevs_own_file_agrees_on_the_shape_we_write(self):
        lines = self.official_lines()
        self.assertEqual(31, len(lines[0].split(";")))
        self.assertTrue(all(len(l.split(";")) == 125 for l in lines[1:]))

    def test_datev_itself_writes_zero_into_festschreibung(self):
        """Independent confirmation that index 113 is the right column."""
        for line in self.official_lines()[2:]:
            self.assertEqual("0", line.split(";")[extf.FESTSCHREIBUNG])

    def test_datev_itself_leaves_bu_schluessel_and_belegfeld1_empty(self):
        """Both are optional. Our validator must not be stricter than DATEV."""
        row = self.official_lines()[2].split(";")
        self.assertEqual('""', row[extf.BU_SCHLUESSEL])
        self.assertEqual('""', row[extf.BELEGFELD1])

    def test_datevs_own_sample_is_utf8_without_a_bom(self):
        """Recorded because it contradicts DATEV's own Zeichensatz page.

        That page says CP1252 is the default and Unicode is read only "sofern
        die ByteOrderMark mitgeliefert wird". This file is UTF-8 and has NO
        BOM. We therefore write cp1252 — the documented default, and the only
        encoding the KrStaPv import app supports at all.
        """
        raw = self.OFFICIAL.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\xc3\xbc", raw)          # ü as UTF-8
        self.assertNotIn(b"\xfc", raw)           # not as cp1252
        self.assertEqual("cp1252", extf.ENCODING)


class TestAControlCharacterCannotBreakTheRow(_ExtfCase):
    """A raw CR or LF inside a quoted field is a second physical record.

    ``_q`` already neutralises the quote and the semicolon for exactly this
    reason — a shifted column is a booking against the wrong Konto. A line
    break is the same class of defect and reaches us the same way: OCR reading
    a two-line supplier name off a letterhead.
    """

    def test_a_linefeed_in_the_buchungstext_does_not_split_the_row(self):
        raw = self.render(buchung(buchungstext="Müller\nGmbH"))
        self.assertEqual(3, len([l for l in raw.split(b"\r\n") if l]))
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_a_carriage_return_in_the_buchungstext_does_not_split_the_row(self):
        raw = self.render(buchung(buchungstext="Müller\rGmbH"))
        self.assertEqual(3, len([l for l in raw.split(b"\r\n") if l]))
        self.assertNotIn(b"\r", raw.replace(b"\r\n", b""))

    def test_the_row_still_has_its_125_columns(self):
        raw = self.render(buchung(buchungstext="Müller\r\nGmbH"))
        zeile = raw.split(b"\r\n")[2]
        self.assertEqual(125, len(zeile.split(b";")))
