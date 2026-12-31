"""What may become an observation — and the enum that keeps the model out."""
import unittest

from app.learn import store
from app.learn.observations import SCOPES, LearnInputError, SourceKind, record
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class TestSourceKind(unittest.TestCase):
    def test_there_are_exactly_three_and_none_of_them_is_the_model(self):
        # This test fails the day a fourth member is added, which is the point:
        # the absence of a model source IS the enforcement (spec D5).
        self.assertEqual(
            {"KORREKTUR", "BESTAETIGT", "HISTORIE"},
            {member.value for member in SourceKind},
        )

    def test_scopes_are_a_closed_set(self):
        self.assertIn("buchung.konto", SCOPES)
        self.assertNotIn("", SCOPES)


class TestRecord(_StoreCase):
    def test_it_stores_the_normalised_key_and_its_version(self):
        record("muster-gmbh", "buchung.konto", "Telekom Deutschland G.m.b.H.",
               "6805", SourceKind.HISTORIE, "RE-0041")
        rows = store.read_observations("muster-gmbh", "buchung.konto", "telekom deutschland")
        self.assertEqual(1, len(rows))
        self.assertEqual("Telekom Deutschland G.m.b.H.", rows[0]["key_raw"])
        self.assertEqual("6805", rows[0]["value"])
        self.assertEqual(1, rows[0]["norm_version"])

    def test_a_plain_string_source_kind_is_accepted_if_it_is_in_the_enum(self):
        record("muster-gmbh", "buchung.konto", "Telekom GmbH", "6805",
               "BESTAETIGT", "vorschlag-1")
        self.assertEqual(1, store.count_observations("muster-gmbh"))

    def test_a_source_the_enum_does_not_know_is_refused_in_german(self):
        for bad in ("MODELL", "LLM", "model", "", "ANGENOMMEN"):
            with self.subTest(bad=bad):
                with self.assertRaises(LearnInputError) as caught:
                    record("muster-gmbh", "buchung.konto", "Telekom GmbH", "6805",
                           bad, "x")
                self.assertIn("Herkunft", str(caught.exception))
        self.assertEqual(0, store.count_observations("muster-gmbh"))

    def test_an_unknown_scope_is_refused_and_names_what_is_allowed(self):
        with self.assertRaises(LearnInputError) as caught:
            record("muster-gmbh", "buchung.irgendwas", "Telekom GmbH", "6805",
                   SourceKind.HISTORIE, "x")
        self.assertIn("buchung.konto", str(caught.exception))

    def test_an_empty_key_or_value_is_refused(self):
        with self.assertRaises(LearnInputError):
            record("muster-gmbh", "buchung.konto", "   ", "6805",
                   SourceKind.HISTORIE, "x")
        with self.assertRaises(LearnInputError):
            record("muster-gmbh", "buchung.konto", "Telekom GmbH", "  ",
                   SourceKind.HISTORIE, "x")
        with self.assertRaises(LearnInputError):
            record("", "buchung.konto", "Telekom GmbH", "6805",
                   SourceKind.HISTORIE, "x")
        self.assertEqual(0, store.count_observations("muster-gmbh"))

    def test_three_spellings_of_one_vendor_land_on_one_key(self):
        for raw in ("Telekom Deutschland GmbH", "TELEKOM DEUTSCHLAND GMBH",
                    "Telekom Deutschland G.m.b.H."):
            record("muster-gmbh", "buchung.konto", raw, "6805",
                   SourceKind.HISTORIE, raw)
        rows = store.read_observations("muster-gmbh", "buchung.konto", "telekom deutschland")
        self.assertEqual(3, len(rows))


if __name__ == "__main__":
    unittest.main()
