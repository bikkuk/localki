"""Three lookups must all say EINDEUTIG, or the booking does not exist (D3, D4)."""
from decimal import Decimal

from app.datev import proposal
from app.datev.buchung import Belegart, Provenienz, SOLL
from app.datev.profile import DatevProfile
from app.learn.observations import SourceKind, record
from engines.spreadsheet.tests.test_learn_store import _StoreCase

PROFILE = DatevProfile(
    project_id="muster-gmbh", beraternummer="1001", mandantennummer="456",
    wirtschaftsjahr_beginn="20260101", sachkontenlaenge=4,
    kontenrahmen="SKR03", waehrung="EUR",
)


class _ProposalCase(_StoreCase):
    def learn(self, scope, value, times=40, vendor="Telekom Deutschland GmbH"):
        for i in range(times):
            record("muster-gmbh", scope, vendor, value, SourceKind.HISTORIE,
                   f"{scope}-{value}-{i}")

    def learn_all(self, times=40, vendor="Telekom Deutschland GmbH"):
        self.learn("buchung.konto", "6815", times, vendor)
        self.learn("buchung.gegenkonto", "70000", times, vendor)
        self.learn("buchung.bu_schluessel", "9", times, vendor)

    def beleg(self, **over):
        fields = dict(document_id="doc-1", lieferant="Telekom Deutschland GmbH",
                      brutto=Decimal("1234.56"), belegdatum="21.02.2026",
                      rechnungsnummer="RE-2026-0001")
        fields.update(over)
        return proposal.Beleg(**fields)

    def run_it(self, *belege, belegart=Belegart.EINGANG,
               von="20260101", bis="20261231"):
        return proposal.propose("muster-gmbh", PROFILE, belegart, list(belege),
                                von, bis)


class TestAComplete(_ProposalCase):
    def test_a_vendor_booked_forty_times_becomes_a_row_carrying_that_konto(self):
        self.learn_all()
        result = self.run_it(self.beleg())
        self.assertEqual((), result.ausschluesse)
        buchung, = result.buchungen
        self.assertEqual("6815", buchung.konto.value)
        self.assertEqual("70000", buchung.gegenkonto.value)
        self.assertEqual("9", buchung.bu_schluessel.value)
        self.assertEqual(Provenienz.MUSTER, buchung.konto.provenienz)
        self.assertEqual(40, buchung.konto.anzahl)
        self.assertEqual(Decimal("1234.56"), buchung.umsatz)
        self.assertEqual("2102", buchung.belegdatum)
        self.assertEqual(SOLL, buchung.soll_haben)

    def test_an_ausgangsrechnung_books_the_other_direction(self):
        self.learn_all()
        result = self.run_it(self.beleg(), belegart=Belegart.AUSGANG)
        self.assertEqual("H", result.buchungen[0].soll_haben)

    def test_the_buchungstext_is_the_vendor_and_belegfeld1_the_invoice_number(self):
        self.learn_all()
        buchung, = self.run_it(self.beleg()).buchungen
        self.assertEqual("Telekom Deutschland GmbH", buchung.buchungstext)
        self.assertEqual("RE-2026-0001", buchung.belegfeld1)


class TestTheLearningSide(_ProposalCase):
    def test_two_observations_is_ZU_WENIG_and_produces_no_row(self):
        self.learn_all(times=2)
        result = self.run_it(self.beleg())
        self.assertEqual((), result.buchungen)
        ausschluss, = result.ausschluesse
        self.assertIn("erst 2", ausschluss.grund_de)

    def test_a_known_konto_with_an_unknown_gegenkonto_is_still_an_exclusion(self):
        self.learn("buchung.konto", "6815")
        self.learn("buchung.bu_schluessel", "9")
        result = self.run_it(self.beleg())
        self.assertEqual((), result.buchungen)
        self.assertIn("Gegenkonto", result.ausschluesse[0].grund_de)

    def test_two_competing_konten_name_both_and_refuse_to_choose(self):
        self.learn("buchung.konto", "6815", times=20)
        self.learn("buchung.konto", "6805", times=20)
        self.learn("buchung.gegenkonto", "70000")
        self.learn("buchung.bu_schluessel", "9")
        result = self.run_it(self.beleg())
        self.assertEqual((), result.buchungen)
        grund = result.ausschluesse[0].grund_de
        self.assertIn("6815", grund)
        self.assertIn("6805", grund)

    def test_an_unknown_vendor_is_never_matched_to_a_similar_one(self):
        self.learn_all()
        result = self.run_it(self.beleg(lieferant="Telefónica Germany GmbH & Co. OHG"))
        self.assertEqual((), result.buchungen)


class TestTheDocumentSide(_ProposalCase):
    def test_an_unrecognised_brutto_never_reaches_a_datev_file(self):
        self.learn_all()
        result = self.run_it(self.beleg(brutto=None))
        self.assertEqual((), result.buchungen)
        self.assertIn("Betrag", result.ausschluesse[0].grund_de)

    def test_a_beleg_outside_the_wirtschaftsjahr_is_excluded(self):
        self.learn_all()
        result = self.run_it(self.beleg(belegdatum="21.02.2025"))
        self.assertEqual((), result.buchungen)
        self.assertIn("Wirtschaftsjahr", result.ausschluesse[0].grund_de)

    def test_an_unparsable_date_is_excluded_rather_than_assumed(self):
        self.learn_all()
        result = self.run_it(self.beleg(belegdatum="Februar"))
        self.assertEqual((), result.buchungen)
        self.assertIn("Belegdatum", result.ausschluesse[0].grund_de)

    def test_a_beleg_without_a_lieferant_is_excluded_not_looked_up_as_empty(self):
        self.learn_all()
        result = self.run_it(self.beleg(lieferant=""))
        self.assertEqual((), result.buchungen)
        self.assertIn("Lieferant", result.ausschluesse[0].grund_de)

    def test_a_negative_total_is_excluded_rather_than_flipped_to_haben(self):
        """Flipping the direction would be a judgment about a credit note."""
        self.learn_all()
        result = self.run_it(self.beleg(brutto=Decimal("-99.00")))
        self.assertEqual((), result.buchungen)

    def test_good_and_bad_belege_in_one_run_are_kept_apart(self):
        self.learn_all()
        result = self.run_it(self.beleg(),
                             self.beleg(document_id="doc-2", lieferant="Unbekannt GmbH"))
        self.assertEqual(1, len(result.buchungen))
        self.assertEqual(1, len(result.ausschluesse))
        self.assertEqual("doc-2", result.ausschluesse[0].document_id)


class TestTheOfficialFieldLimits(_ProposalCase):
    """developer.datev.de, fields #11 and #14 — read 2026-08-01."""

    def test_a_belegnummer_datev_forbids_excludes_the_beleg_rather_than_stripping(self):
        """It is DATEV's key for clearing offene Posten. Altering it is worse."""
        self.learn_all()
        result = self.run_it(self.beleg(rechnungsnummer="RE 2026.0041"))
        self.assertEqual((), result.buchungen)
        grund = result.ausschluesse[0].grund_de
        self.assertIn("Belegfeld 1", grund)
        self.assertIn("offene Posten", grund)

    def test_a_beleg_without_any_rechnungsnummer_still_exports(self):
        """DATEV marks Belegfeld 1 Necessary=0 and its own Musterdatei has "".

        An earlier version of this test asserted the opposite. Refusing here
        would have dropped bookings DATEV accepts — our rule, not the format's.
        """
        self.learn_all()
        result = self.run_it(self.beleg(rechnungsnummer=""))
        self.assertEqual((), result.ausschluesse)
        self.assertEqual("", result.buchungen[0].belegfeld1)

    def test_datevs_own_documented_example_number_is_accepted(self):
        self.learn_all()
        result = self.run_it(self.beleg(rechnungsnummer="Rg32029/2024"))
        self.assertEqual(1, len(result.buchungen))

    def test_a_long_vendor_name_is_shortened_to_60_and_the_report_says_so(self):
        """A label may be shortened where a key may not — but never silently."""
        lang = "Stadtwerke München Versorgungs- und Verkehrsgesellschaft mbH & Co. KG"
        self.assertGreater(len(lang), 60)
        self.learn_all(vendor=lang)
        result = self.run_it(self.beleg(lieferant=lang))
        buchung, = result.buchungen
        self.assertEqual(60, len(buchung.buchungstext))
        self.assertEqual(1, len(result.hinweise))
        self.assertIn("gekürzt", result.hinweise[0])

    def test_a_name_of_exactly_60_is_left_alone_and_produces_no_hinweis(self):
        name = "M" * 60
        self.learn_all(vendor=name)
        result = self.run_it(self.beleg(lieferant=name))
        self.assertEqual(name, result.buchungen[0].buchungstext)
        self.assertEqual((), result.hinweise)


class TestTheRequestedPeriod(_ProposalCase):
    """The Stapel says von-bis in its header, so its rows must honour von-bis.

    The Wirtschaftsjahr is the profile's constraint and stays. This is the
    batch's, and it is narrower: exporting February must not ship a December
    invoice just because both fall in the same fiscal year.
    """

    def test_a_beleg_inside_the_wirtschaftsjahr_but_outside_the_period_is_excluded(self):
        self.learn_all()
        result = self.run_it(self.beleg(belegdatum="31.12.2026"),
                             von="20260201", bis="20260228")
        self.assertEqual((), result.buchungen)
        ausschluss, = result.ausschluesse
        self.assertIn("31.12.2026", ausschluss.grund_de)
        self.assertIn("Zeitraum", ausschluss.grund_de)

    def test_both_bounds_of_the_requested_period_are_inclusive(self):
        self.learn_all()
        for tag, datum in (("erster", "01.02.2026"), ("letzter", "28.02.2026")):
            with self.subTest(tag=tag):
                result = self.run_it(self.beleg(belegdatum=datum),
                                     von="20260201", bis="20260228")
                self.assertEqual((), result.ausschluesse)
                self.assertEqual(1, len(result.buchungen))

    def test_the_day_before_the_period_is_excluded(self):
        self.learn_all()
        result = self.run_it(self.beleg(belegdatum="31.01.2026"),
                             von="20260201", bis="20260228")
        self.assertEqual((), result.buchungen)


class TestControlCharactersInTheBuchungstext(_ProposalCase):
    def test_a_line_break_from_OCR_is_collapsed_and_named_in_the_report(self):
        self.learn_all(vendor="Müller\nGmbH")
        result = self.run_it(self.beleg(lieferant="Müller\nGmbH"))
        buchung, = result.buchungen
        self.assertEqual("Müller GmbH", buchung.buchungstext)
        self.assertTrue(any("Zeilenumbruch" in h for h in result.hinweise),
                        f"the change was not named: {result.hinweise}")
