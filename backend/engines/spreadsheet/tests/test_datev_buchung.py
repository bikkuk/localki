"""A booking carries where every field came from — and never a model."""
import unittest
from decimal import Decimal

from app.datev.buchung import Belegart, Buchung, Feld, HABEN, Provenienz, SOLL


def _feld(value, prov=Provenienz.MUSTER, n=40):
    return Feld(value=value, provenienz=prov, anzahl=n)


class TestBuchung(unittest.TestCase):
    def make(self, **over):
        fields = dict(
            umsatz=Decimal("1234.56"), soll_haben=SOLL,
            konto=_feld("6815"), gegenkonto=_feld("70000"),
            bu_schluessel=_feld("9"), belegdatum="2102",
            belegfeld1="RE-2026-0001", buchungstext="Telekom Deutschland GmbH",
            belegart=Belegart.EINGANG,
        )
        fields.update(over)
        return Buchung(**fields)

    def test_it_is_frozen(self):
        buchung = self.make()
        with self.assertRaises(Exception):
            buchung.umsatz = Decimal("1")

    def test_a_negative_amount_is_refused_because_direction_lives_in_soll_haben(self):
        with self.assertRaises(ValueError):
            self.make(umsatz=Decimal("-1234.56"))

    def test_a_zero_amount_is_not_a_booking(self):
        with self.assertRaises(ValueError):
            self.make(umsatz=Decimal("0.00"))

    def test_a_float_amount_is_refused_outright(self):
        with self.assertRaises(TypeError):
            self.make(umsatz=1234.56)

    def test_the_amount_renders_with_a_german_comma(self):
        self.assertEqual("1234,56", self.make().umsatz_de)
        self.assertEqual("24,95", self.make(umsatz=Decimal("24.95")).umsatz_de)
        self.assertEqual("5950,00", self.make(umsatz=Decimal("5950")).umsatz_de)

    def test_only_S_and_H_are_directions(self):
        self.assertEqual("S", SOLL)
        self.assertEqual("H", HABEN)
        with self.assertRaises(ValueError):
            self.make(soll_haben="X")

    def test_belegdatum_must_be_TTMM(self):
        with self.assertRaises(ValueError):
            self.make(belegdatum="21.02.2026")
        with self.assertRaises(ValueError):
            self.make(belegdatum="0231")     # month 31 does not exist

    def test_an_unknown_belegart_is_refused(self):
        with self.assertRaises(ValueError):
            self.make(belegart="STORNO")


class TestFeld(unittest.TestCase):
    def test_an_empty_value_is_not_a_field(self):
        with self.assertRaises(ValueError):
            Feld("", Provenienz.MUSTER)

    def test_an_unknown_provenance_is_refused(self):
        with self.assertRaises(ValueError):
            Feld("6815", "MODELL")


class TestProvenienz(unittest.TestCase):
    def test_there_are_exactly_four_and_none_of_them_is_the_model(self):
        self.assertEqual({"REGEL", "MUSTER", "BESTAETIGT", "PROFIL"},
                         set(Provenienz.ALL))
