"""We check our own file before she ever sees it (5.7a D9)."""
import unittest
from decimal import Decimal

from app.datev import extf, validate
from app.datev.buchung import Belegart, Buchung, Feld, Provenienz, SOLL
from app.datev.profile import DatevProfile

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
        belegdatum="2102", belegfeld1="RE-1",
        buchungstext="Telekom Deutschland GmbH", belegart=Belegart.EINGANG,
    )
    fields.update(over)
    return Buchung(**fields)


class _ValidateCase(unittest.TestCase):
    def render(self, *buchungen):
        return extf.render(PROFILE, Belegart.EINGANG, "20260201", "20260228",
                           list(buchungen) or [buchung()],
                           erzeugt_am="20260801120000000")


class TestAGoodFile(_ValidateCase):
    def test_it_passes(self):
        validate.check(self.render(), PROFILE)

    def test_a_five_digit_personenkonto_is_allowed_at_sachkontenlaenge_four(self):
        validate.check(self.render(buchung(gegenkonto=Feld("70000", Provenienz.MUSTER, 4))),
                       PROFILE)


class TestARefusal(_ValidateCase):
    def test_a_konto_beyond_her_sachkontenlaenge_is_refused(self):
        raw = self.render(buchung(konto=Feld("1200000", Provenienz.MUSTER, 40)))
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("Sachkontenlänge", str(caught.exception))

    def test_a_wrong_column_count_is_refused(self):
        raw = self.render().replace(b"\r\n24,95;", b"\r\n24,95;zuviel;")
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("Spalten", str(caught.exception))

    def test_an_amount_written_with_a_point_would_be_refused(self):
        raw = self.render().replace(b"\r\n24,95;", b"\r\n24.95;")
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("kein DATEV-Betrag", str(caught.exception))

    def test_a_negative_amount_in_the_bytes_is_refused(self):
        raw = self.render().replace(b"\r\n24,95;", b"\r\n-24,95;")
        with self.assertRaises(validate.ExportRefused):
            validate.check(raw, PROFILE)

    def test_a_non_numeric_bu_schluessel_is_refused(self):
        raw = self.render(buchung(bu_schluessel=Feld("A9", Provenienz.MUSTER, 40)))
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("BU-Schl", str(caught.exception))

    def test_a_broken_belegdatum_in_the_bytes_is_refused(self):
        raw = self.render().replace(b';2102;"RE-1"', b';9999;"RE-1"')
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("TTMM", str(caught.exception))

    def test_a_file_with_no_bookings_at_all_is_refused(self):
        raw = extf.render(PROFILE, Belegart.EINGANG, "20260201", "20260228", [],
                          erzeugt_am="20260801120000000")
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("keine einzige Buchung", str(caught.exception))


class TestEncodability(unittest.TestCase):
    def test_a_character_cp1252_cannot_hold_refuses_and_never_transliterates(self):
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check_encodable(["Đurđević GmbH"])
        message = str(caught.exception)
        self.assertIn("nicht darstellbar", message)
        self.assertNotIn("Durdevic", message)

    def test_ordinary_german_text_passes(self):
        validate.check_encodable(["Stadtwerke München GmbH", "Grün & Söhne KG",
                                  "Preisnachlass 3 €"])


class TestAgainstTheOfficialSpec(_ValidateCase):
    """Every pattern here is transcribed from developer.datev.de, 2026-08-01."""

    def test_an_empty_festschreibung_field_is_refused(self):
        """Empty means DATEV festschreibt the stapel on import, unreviewed."""
        raw = self.render()
        broken = raw.decode("cp1252").split("\r\n")
        cells = broken[2].split(";")
        cells[113] = ""
        broken[2] = ";".join(cells)
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check("\r\n".join(broken).encode("cp1252"), PROFILE)
        self.assertIn("automatisch festgeschrieben", str(caught.exception))

    def test_a_belegnummer_with_a_space_is_refused(self):
        raw = self.render(buchung(belegfeld1="RE 2026 0001"))
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("Belegfeld 1", str(caught.exception))

    def test_a_belegnummer_with_a_dot_or_an_umlaut_is_refused(self):
        for nummer in ("RE.2026.0001", "RECHNUNG-MÜLLER-1", "RE;1"):
            with self.assertRaises(validate.ExportRefused):
                validate.check(self.render(buchung(belegfeld1=nummer)), PROFILE)

    def test_the_documented_example_belegnummer_passes(self):
        validate.check(self.render(buchung(belegfeld1="Rg32029/2024")), PROFILE)

    def test_a_belegnummer_over_36_characters_is_refused(self):
        with self.assertRaises(validate.ExportRefused):
            validate.check(self.render(buchung(belegfeld1="R" * 37)), PROFILE)

    def test_a_buchungstext_over_60_characters_is_refused(self):
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(self.render(buchung(buchungstext="M" * 61)), PROFILE)
        self.assertIn("60 Zeichen", str(caught.exception))

    def test_a_buchungstext_of_exactly_60_passes(self):
        validate.check(self.render(buchung(buchungstext="M" * 60)), PROFILE)

    def test_an_amount_of_zero_is_refused_as_the_spec_requires(self):
        raw = self.render().replace(b"\r\n24,95;", b"\r\n0,00;")
        with self.assertRaises(validate.ExportRefused):
            validate.check(raw, PROFILE)

    def test_an_all_zero_konto_is_refused(self):
        raw = self.render().replace(b";1200;4940;", b";0000;4940;")
        with self.assertRaises(validate.ExportRefused):
            validate.check(raw, PROFILE)

    def test_a_five_digit_bu_schluessel_is_refused(self):
        raw = self.render(buchung(bu_schluessel=Feld("12345", Provenienz.MUSTER, 4)))
        with self.assertRaises(validate.ExportRefused) as caught:
            validate.check(raw, PROFILE)
        self.assertIn("BU-Schl", str(caught.exception))

    def test_a_four_digit_bu_schluessel_passes_as_the_official_regex_requires(self):
        validate.check(self.render(buchung(bu_schluessel=Feld("0009", Provenienz.MUSTER, 4))),
                       PROFILE)


class TestAControlCharacterInTheBytes(_ValidateCase):
    """The renderer prevents this; the validator proves it, on the bytes.

    Splitting on "\r\n" alone cannot see a lone LF, so a broken row would
    otherwise pass with the right column count and reach DATEV.
    """

    def test_a_lone_linefeed_inside_a_field_is_refused(self):
        broken = self.render().replace(b"Telekom Deutschland GmbH",
                                       b"Telekom\nGmbH")
        with self.assertRaises(validate.ExportRefused):
            validate.check(broken, PROFILE)

    def test_a_lone_carriage_return_inside_a_field_is_refused(self):
        broken = self.render().replace(b"Telekom Deutschland GmbH",
                                       b"Telekom\rGmbH")
        with self.assertRaises(validate.ExportRefused):
            validate.check(broken, PROFILE)
