"""The normaliser is the phase's load-bearing claim, so it is tested first.

Spec §2.1 measured `nomic-embed-text` scoring "Telekom Deutschland GmbH"
at 0.8922 against its own "G.m.b.H." spelling and 0.8263 against
Telefónica Germany — a competitor. A 0.066 gap is not a threshold, so
identity here is decided by deterministic rules or not at all.
"""
import unittest

from app.learn.normalize import NORM_VERSION, normalize_key


class TestTheVendorTableFromTheSpec(unittest.TestCase):
    """Spec §2.1, turned into the assertion the design rests on."""

    def test_the_three_telekom_spellings_are_one_key(self):
        keys = {
            normalize_key("Telekom Deutschland GmbH"),
            normalize_key("TELEKOM DEUTSCHLAND GMBH"),
            normalize_key("Telekom Deutschland G.m.b.H."),
        }
        self.assertEqual(1, len(keys), f"should collapse to one key, got {keys}")
        self.assertEqual("telekom deutschland", keys.pop())

    def test_a_competitor_does_not_collapse_into_it(self):
        # 0.8263 by cosine similarity — closer than the punctuation variant of
        # the same company. Deterministically, it is simply a different key.
        self.assertNotEqual(
            normalize_key("Telekom Deutschland GmbH"),
            normalize_key("Telefónica Germany GmbH & Co. OHG"),
        )
        self.assertNotEqual(
            normalize_key("Telekom Deutschland GmbH"),
            normalize_key("Vodafone GmbH"),
        )

    def test_umlaut_and_transliterated_spellings_are_one_key(self):
        self.assertEqual(
            normalize_key("Stadtwerke München GmbH"),
            normalize_key("Stadtwerke Muenchen GmbH"),
        )

    def test_the_accent_in_telefonica_is_folded_but_the_name_survives(self):
        self.assertEqual(
            normalize_key("Telefónica Germany GmbH & Co. OHG"),
            normalize_key("Telefonica Germany GmbH & Co. OHG"),
        )
        self.assertIn("telefonica", normalize_key("Telefónica Germany GmbH & Co. OHG"))

    def test_eszett_folds_the_way_german_spells_it(self):
        self.assertEqual(normalize_key("Straßen AG"), normalize_key("Strassen AG"))


class TestLegalForms(unittest.TestCase):
    def test_legal_forms_are_dropped_as_whole_tokens(self):
        self.assertEqual("mueller", normalize_key("Müller GmbH & Co. KG"))
        self.assertEqual("mueller", normalize_key("Mueller e.K."))
        self.assertEqual("hansen", normalize_key("Hansen UG (haftungsbeschränkt)"))

    def test_a_legal_form_inside_a_word_is_not_touched(self):
        # "Agentur" begins with "ag"; dropping substrings rather than tokens
        # would silently merge every agency in the ledger.
        self.assertEqual("agentur nord", normalize_key("Agentur Nord GmbH"))
        self.assertIn("kegel", normalize_key("Kegel und Partner KG"))

    def test_a_name_that_is_only_a_legal_form_never_normalises_to_empty(self):
        # An empty key would collapse every unnamed vendor onto one pattern —
        # the worst possible failure of a lookup that must refuse on doubt.
        for raw in ("GmbH", "AG", "e.K.", "&", "   ", "..."):
            with self.subTest(raw=raw):
                self.assertNotEqual("", normalize_key(raw))


class TestTotalAndIdempotent(unittest.TestCase):
    def test_normalising_twice_changes_nothing(self):
        for raw in (
            "Telekom Deutschland G.m.b.H.",
            "Müller GmbH & Co. KG",
            "Telefónica Germany GmbH & Co. OHG",
            "  doppelte   Leerzeichen  ",
            "42",
        ):
            with self.subTest(raw=raw):
                once = normalize_key(raw)
                self.assertEqual(once, normalize_key(once))

    def test_it_never_raises(self):
        for raw in ("", "   ", "\n\t", "🧾", "ß" * 10_000, "---", "1.234,56"):
            with self.subTest(raw=raw[:20]):
                self.assertIsInstance(normalize_key(raw), str)

    def test_the_version_is_an_integer_that_gets_stored_with_every_key(self):
        self.assertIsInstance(NORM_VERSION, int)
        self.assertGreaterEqual(NORM_VERSION, 1)


if __name__ == "__main__":
    unittest.main()
