"""A refusal must not overclaim: "not retrieved" is not "not in the corpus".

The old wording said *"Keine passende Stelle in den Dokumenten gefunden"* on
zero hits — which asserts absence from the Mandant's documents when all that
is known is that retrieval returned nothing. This project has already been
burned by exactly that: a scanned PDF ingested as 30 characters, so every
question about it answered "nicht in den Dokumenten", which reads to a
Steuerberaterin as the app being wrong rather than the file being unreadable.

For the user a false "you have no such document" is materially worse than "I did
not find it" — it ends a search that should have continued.
"""
import unittest
from unittest import mock

from app.harness.facts import FactStore
from app.harness.tools import ToolContext


class _FakeCollection:
    def __init__(self, chunks):
        self._chunks = chunks

    def get(self, where=None, include=None):
        project = (where or {}).get("project_id")
        rows = [c for c in self._chunks if c["meta"]["project_id"] == project]
        return {
            "ids": [f"{c['meta']['document_id']}:{c['meta']['chunk_index']}" for c in rows],
            "documents": [c["text"] for c in rows],
            "metadatas": [c["meta"] for c in rows],
        }


class _FakeStore:
    def __init__(self, chunks):
        self.collection = _FakeCollection(chunks)


def _service_with(chunks):
    from core.ai_core.memory.service import KnowledgeService

    service = KnowledgeService.__new__(KnowledgeService)
    service.vector_store = _FakeStore(chunks)
    return service


def _chunk(project, document, index, text):
    """document_id is a UUID in the real store; filename is what the user reads."""
    return {"text": text,
            "meta": {"project_id": project, "document_id": f"uuid-of-{document}",
                     "filename": document, "chunk_index": index}}


CORPUS = [
    _chunk("muster-gmbh", "steuerbescheid-2025.pdf", 0,
           "Der Umsatzsteuerbescheid weist eine Nachzahlung aus."),
    _chunk("muster-gmbh", "mietvertrag.pdf", 0,
           "Der Mietvertrag laeuft bis 2027 und ist unbefristet verlaengerbar."),
    _chunk("schmidt-gmbh", "fremd.pdf", 0,
           "Dieses Dokument gehoert einem anderen Mandanten."),
]


class TestCorpusMentions(unittest.TestCase):
    def test_a_term_present_in_a_document_is_found_even_if_retrieval_missed_it(self):
        service = _service_with(CORPUS)
        proof = service.corpus_mentions("muster-gmbh", "Umsatzsteuerbescheid")
        self.assertEqual([], proof["missing"])
        self.assertEqual(["steuerbescheid-2025.pdf"],
                         [d["document_id"] for d in proof["documents"]])

    def test_documents_are_named_by_filename_never_by_uuid(self):
        """Found live 2026-07-31: the real store's document_id is a UUID, so
        this said the terms appear in 'd34da75d3faf...'. Noise in a message
        whose whole job is to send the user to the right file."""
        proof = _service_with(CORPUS).corpus_mentions("muster-gmbh", "Umsatzsteuerbescheid")
        self.assertEqual("steuerbescheid-2025.pdf", proof["documents"][0]["document_id"])

    def test_a_substring_match_counts_because_german_compounds(self):
        """'Umsatzsteuer' must find 'Umsatzsteuerbescheid'. Being conservative
        about claiming absence matters more than precision here."""
        proof = _service_with(CORPUS).corpus_mentions("muster-gmbh", "Umsatzsteuer")
        self.assertEqual([], proof["missing"])

    def test_a_term_in_no_document_is_reported_missing(self):
        proof = _service_with(CORPUS).corpus_mentions("muster-gmbh", "Kryptowaehrung")
        self.assertEqual(["kryptowaehrung"], proof["missing"])
        self.assertEqual([], proof["documents"])

    def test_another_mandants_document_is_never_evidence(self):
        proof = _service_with(CORPUS).corpus_mentions("muster-gmbh", "anderen Mandanten")
        self.assertEqual([], proof["documents"])

    def test_stopwords_alone_yield_no_claim_either_way(self):
        proof = _service_with(CORPUS).corpus_mentions("muster-gmbh", "der die das und")
        self.assertEqual([], proof["terms"])
        self.assertEqual([], proof["missing"])


class TestSearchToolWording(unittest.TestCase):
    def _run(self, query, chunks=CORPUS):
        from app.harness import tools

        service = _service_with(chunks)
        service.search = lambda *a, **k: []          # retrieval finds nothing
        with mock.patch.object(tools, "get_knowledge_service", return_value=service):
            return tools.documents_search(
                {"query": query}, ToolContext(project_id="muster-gmbh", store=FactStore())
            )

    def test_terms_that_exist_are_never_reported_as_absent(self):
        result = self._run("Umsatzsteuerbescheid")
        self.assertIn("steuerbescheid-2025.pdf", result.text_de)
        self.assertNotIn("Kein Dokument", result.text_de)
        self.assertEqual("warn", result.tick)

    def test_a_real_absence_is_stated_as_a_complete_check(self):
        result = self._run("Kryptowaehrung")
        self.assertIn("Kein Dokument", result.text_de)
        self.assertIn("vollstaendig", result.text_de.lower())

    def test_an_empty_corpus_claims_nothing_about_terms(self):
        result = self._run("Umsatzsteuerbescheid", chunks=[])
        self.assertNotIn("Kein Dokument dieses Mandanten enthaelt", result.text_de)
        self.assertIn("noch keine Dokumente", result.text_de)


if __name__ == "__main__":
    unittest.main()
