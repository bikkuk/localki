"""A retrieved passage that points somewhere else must not be answered from priors.

Two kinds of pointer show up in a Steuerberaterin's documents, and they need
opposite treatment:

  * **Internal** — "siehe Anlage 2", "vgl. Abschnitt 4.2". The target is in
    her own corpus, so fetch it and show it.
  * **Statute** — "§ 15 Abs. 1 UStG", "Art. 23 DSGVO". The target is NOT in
    the corpus and never will be. This is the dangerous one: qwen2.5 knows
    German tax law approximately and will happily paraphrase §15 UStG from
    memory, which is the "grounded on priors" failure exactly. It must be
    flagged as not looked up, never resolved.
"""
import unittest
from unittest import mock

from app.harness import references
from app.harness.facts import FactStore
from app.harness.tools import ToolContext


class TestDetection(unittest.TestCase):
    def test_statute_references_are_recognised(self):
        found = references.find_references(
            "Die Leistung ist nach § 15 Abs. 1 UStG abziehbar, vgl. auch Art. 23 DSGVO."
        )
        statutes = [r.text for r in found if r.kind == "statute"]
        self.assertIn("§ 15 Abs. 1 UStG", statutes)
        self.assertIn("Art. 23 DSGVO", statutes)

    def test_a_bare_paragraph_sign_still_counts_as_a_statute(self):
        found = references.find_references("Siehe § 4 Nr. 21.")
        self.assertEqual(["statute"], [r.kind for r in found])

    def test_internal_references_are_recognised(self):
        found = references.find_references(
            "Die Aufstellung findet sich in Anlage 2, Details in Abschnitt 4.2."
        )
        internal = [r.text for r in found if r.kind == "internal"]
        self.assertIn("Anlage 2", internal)
        self.assertIn("Abschnitt 4.2", internal)

    def test_prose_without_pointers_yields_nothing(self):
        self.assertEqual([], references.find_references(
            "Der Betrag wurde am 14.03.2026 überwiesen und ist damit beglichen."
        ))

    def test_a_reference_is_reported_once_however_often_it_appears(self):
        found = references.find_references("Anlage 2 ... siehe Anlage 2 ... vgl. Anlage 2")
        self.assertEqual(1, len(found))


class _FakeService:
    def __init__(self, hits, literal=None):
        self._hits = hits
        self._literal = literal or {}
        self.literal_calls = []

    def search(self, *a, **k):
        return self._hits

    def lookup_literal(self, project_id, phrase, limit=3, exclude_texts=None):
        self.literal_calls.append(phrase)
        self.last_excluded = exclude_texts
        return self._literal.get(phrase, [])


def _hit(filename, text, page=-1):
    return {"filename": filename, "text": text, "page_number": page}


class TestSearchResolvesInternalReferences(unittest.TestCase):
    def _run(self, service):
        from app.harness import tools

        with mock.patch.object(tools, "get_knowledge_service", return_value=service):
            return tools.documents_search(
                {"query": "Vorsteuer"}, ToolContext(project_id="muster-gmbh", store=FactStore())
            )

    def test_an_internal_reference_is_fetched_and_shown(self):
        service = _FakeService(
            hits=[_hit("bescheid.pdf", "Die Aufstellung findet sich in Anlage 2.")],
            literal={"Anlage 2": [_hit("bescheid.pdf", "Anlage 2: Aufstellung der Vorsteuer.")]},
        )
        result = self._run(service)
        self.assertIn("Anlage 2", service.literal_calls)
        self.assertIn("Aufstellung der Vorsteuer", result.text_de)
        self.assertIn("Aufgeloeste Verweise", result.text_de)

    def test_the_citing_passage_is_excluded_from_its_own_resolution(self):
        """Found live 2026-07-31: without this, "Anlage 2" resolved to the very
        passage that said "siehe Anlage 2" — a resolution that restates what
        the caller already had, dressed up as new evidence."""
        citing = "Die Aufstellung findet sich in Anlage 2."
        service = _FakeService(
            hits=[_hit("bescheid.pdf", citing)],
            literal={"Anlage 2": [_hit("anlage-2.pdf", "Anlage 2: Aufstellung.")]},
        )
        self._run(service)
        self.assertIn(citing, service.last_excluded)

    def test_a_reference_whose_target_is_already_retrieved_is_not_flagged(self):
        """Found live 2026-07-31: 'Anlage 2' was reported as NOT found while
        Anlage 2 was printed directly above as passage [1] — a warning that
        contradicts its own evidence, which is worse than no warning."""
        service = _FakeService(hits=[
            _hit("anlage-2.pdf", "Anlage 2: Aufstellung der abziehbaren Vorsteuer."),
            _hit("bescheid.pdf", "Die Aufstellung findet sich in Anlage 2."),
        ])
        result = self._run(service)
        self.assertEqual([], service.literal_calls)
        self.assertNotIn("nicht gefunden", result.text_de.lower())
        self.assertEqual("ok", result.tick)

    def test_an_internal_reference_that_cannot_be_found_is_flagged_not_dropped(self):
        service = _FakeService(
            hits=[_hit("bescheid.pdf", "Details siehe Anlage 7.")], literal={}
        )
        result = self._run(service)
        self.assertIn("Anlage 7", result.text_de)
        self.assertIn("nicht gefunden", result.text_de.lower())
        self.assertEqual("warn", result.tick)

    def test_a_statute_is_never_looked_up_and_is_explicitly_flagged(self):
        service = _FakeService(
            hits=[_hit("bescheid.pdf", "Abziehbar nach § 15 Abs. 1 UStG.")], literal={}
        )
        result = self._run(service)
        self.assertEqual([], service.literal_calls)     # no fetch attempted
        self.assertIn("§ 15 Abs. 1 UStG", result.text_de)
        self.assertIn("Gesetzestext", result.text_de)
        self.assertIn("nicht aus dem Gedaechtnis", result.text_de)

    def test_a_passage_without_references_is_unchanged(self):
        service = _FakeService(hits=[_hit("bescheid.pdf", "Der Betrag ist beglichen.")])
        result = self._run(service)
        self.assertNotIn("Verweise", result.text_de)
        self.assertEqual("ok", result.tick)

    def test_the_second_pass_is_capped(self):
        text = " ".join(f"siehe Anlage {n}." for n in range(1, 12))
        service = _FakeService(hits=[_hit("bescheid.pdf", text)], literal={})
        self._run(service)
        self.assertLessEqual(len(service.literal_calls), references.MAX_RESOLVED)


if __name__ == "__main__":
    unittest.main()
