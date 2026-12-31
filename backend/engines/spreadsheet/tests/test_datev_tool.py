"""The harness tool — it exports, it refuses, and it registers no fact."""
import tempfile
from pathlib import Path
from unittest import mock

from app.datev import profile, store
from app.harness import registry, tools
from app.harness.facts import FactStore
from app.harness.tools import ToolContext
from app.learn.observations import SourceKind, record
from app.ocr import store as ocr_store
from app.ocr.document import OcrPage
from app.ocr.fields import BelegField
from engines.spreadsheet.tests.test_learn_store import _StoreCase


class _ToolCase(_StoreCase):
    def setUp(self):
        super().setUp()
        self._patch_path(profile, "db_path")
        self._patch_path(store, "db_path")
        self._patch_path(ocr_store, "db_path")
        self.store = FactStore()
        self.ctx = ToolContext(project_id="muster-gmbh", store=self.store)
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        patch = mock.patch("app.core.config.settings.app_home", Path(self.home.name))
        patch.start()
        self.addCleanup(patch.stop)

    def with_profile(self):
        profile.save("muster-gmbh", beraternummer="1001", mandantennummer="456",
                     wirtschaftsjahr_beginn="20260101", sachkontenlaenge=4,
                     kontenrahmen="SKR03", waehrung="EUR")

    def store_beleg(self, document_id="doc-1"):
        page = OcrPage(page_no=1, width=1240, height=1754, text="Rechnung",
                       mean_confidence=0.97)
        box = (0.0, 0.0, 10.0, 10.0)
        found = [
            BelegField("lieferant", "Telekom Deutschland GmbH", None, 1, box, 0.99, "t"),
            BelegField("brutto", "1.234,56", 1234.56, 1, box, 0.99, "t"),
            BelegField("belegdatum", "21.02.2026", None, 1, box, 0.99, "t"),
            BelegField("rechnungsnummer", "RE-1", None, 1, box, 0.99, "t"),
        ]
        ocr_store.save_document("muster-gmbh", document_id, f"{document_id}.pdf",
                                [page], found)

    def learn_all(self, times=40, vendor="Telekom Deutschland GmbH"):
        for scope, value in (("buchung.konto", "6815"),
                             ("buchung.gegenkonto", "70000"),
                             ("buchung.bu_schluessel", "9")):
            for i in range(times):
                record("muster-gmbh", scope, vendor, value, SourceKind.HISTORIE,
                       f"{scope}-{i}")

    def run_tool(self, **args):
        payload = dict(belegart="EINGANG", von="20260201", bis="20260228")
        payload.update(args)
        return tools.export_datev(payload, self.ctx)


class TestTheRegistryEntry(_ToolCase):
    def test_the_model_may_call_it_and_is_told_not_to_invent_a_konto(self):
        names = [spec.name for spec in registry.model_tools()]
        self.assertIn("datev.export_stapel", names)
        spec = next(s for s in registry.REGISTRY if s.name == "datev.export_stapel")
        self.assertIn("AUSSCHLIESSLICH", spec.description_de)
        self.assertIn("niemals", spec.description_de)


class TestTheHandler(_ToolCase):
    def test_without_a_period_it_asks_rather_than_assuming_one(self):
        result = self.run_tool(von="", bis="")
        self.assertEqual("warn", result.tick)
        self.assertIn("Zeitraum", result.text_de)

    def test_without_a_profile_it_returns_the_german_refusal(self):
        result = self.run_tool()
        self.assertEqual("warn", result.tick)
        self.assertIn("DATEV-Einstellungen", result.text_de)

    def test_a_complete_run_reports_and_says_it_is_not_festgeschrieben(self):
        self.with_profile()
        self.store_beleg()
        self.learn_all()
        result = self.run_tool()
        self.assertEqual("ok", result.tick)
        self.assertIn("1 Buchung", result.text_de)
        self.assertIn("NICHT festgeschrieben", result.text_de)

    def test_it_registers_no_fact_so_the_money_lint_still_redacts_the_figures(self):
        self.with_profile()
        self.store_beleg()
        self.learn_all()
        self.run_tool()
        self.assertEqual([], self.store.all())

    def test_an_unexportable_beleg_warns_and_names_the_document(self):
        self.with_profile()
        self.store_beleg()
        result = self.run_tool()
        self.assertEqual("warn", result.tick)
        self.assertIn("doc-1", result.text_de)
