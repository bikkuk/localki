from __future__ import annotations
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from core.ai_core.context.engine import ContextEngine
from core.ai_core.agents.ollama_chat import OllamaChatClient
from core.ai_core.agents.query_intelligence import QueryIntelligence, QueryMode
from core.ai_core.memory.service import KnowledgeService
from core.ai_core.memory.help_kb import HelpKnowledgeBase
from core.ai_core.memory.learning_db import write_turn, search_corrections
from app.core.config import settings

_CORRECTION_TOP_K = 2  # Blueprint §4 correction_top_k
from typing import Generator, Optional


def _audit_log_path() -> Path:
    # Resolved from app settings at call time (trust repair 2.6); the
    # /audit-log route in app.api.routes.knowledge reads the same file.
    return Path(settings.app_home) / "audit.jsonl"

# Matches "Label 48.000" or "Umsatz: 73.000 EUR" — captures (label, numeric_value)
_LABEL_VALUE_RE = re.compile(
    r'\b([A-ZÄÖÜa-zäöüß][A-ZÄÖÜa-zäöüß\w-]{2,})\s*:?\s+(\d[\d.,]+)\s*(?:EUR|€|T€|TEUR|%)?',
    re.UNICODE,
)


class RAGAgent:
    def __init__(
        self,
        ollama_base_url: str,
        chat_model: str,
        knowledge_service: KnowledgeService,
        context_engine: Optional[ContextEngine] = None,
        help_kb: Optional[HelpKnowledgeBase] = None,
    ):
        self.chat = OllamaChatClient(base_url=ollama_base_url, model=chat_model)
        self.knowledge = knowledge_service
        self.context_engine = context_engine or ContextEngine()
        self.query_intel = QueryIntelligence()
        self.help_kb = help_kb

    def _write_audit(self, project_id: str, query: str, sources: list[dict]) -> None:
        """Append one audit record to the local audit log. Never raises."""
        try:
            audit_log_path = _audit_log_path()
            audit_log_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "project_id": project_id,
                "query": query,
                "source_count": len(sources),
                "sources": [
                    {
                        "filename": s["filename"],
                        "score": s["score"],
                        "doc_category": s.get("doc_category", ""),
                        "fiscal_year": s.get("fiscal_year", ""),
                        "client_id": s.get("client_id", ""),
                    }
                    for s in sources
                ],
            }
            with open(audit_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.knowledge.touch_project(project_id, "last_queried_at")
        except Exception:
            pass  # audit failure must never break the answer

    def _context_card_block(self, project_id: str) -> str:
        """Return the [MANDANT KONTEXT] system-prompt block, or '' if card is empty."""
        try:
            from core.ai_core.memory.context_card import get_context_card
            card = get_context_card(project_id, self.knowledge.data_dir)
            if not card:
                return ""
            lines = "\n".join(f"{k}: {v}" for k, v in card.items())
            return f"[MANDANT KONTEXT]\n{lines}\n"
        except Exception:
            return ""

    def _corrections_block(self, project_id: str, query: str) -> str:
        """Return the [KORREKTUREN] system-prompt block, or '' if none found."""
        try:
            corrections = search_corrections(project_id, query, top_k=_CORRECTION_TOP_K)
            if not corrections:
                return ""
            parts = []
            for c in corrections:
                parts.append(f"Regel: {c['rule']}\nGilt wenn: {c['applies_when']}")
            return "[KORREKTUREN]\n" + "\n---\n".join(parts) + "\n"
        except Exception:
            return ""

    def _build_prompts(
        self, project_id: str, query: str, top_k: int = 5
    ) -> tuple[str, str, list[dict], str | None, str | None]:
        """Returns (system_prompt, user_prompt, hits, rewritten_query, mode_str).
        rewritten_query is non-None when the query was rewritten.
        mode_str is the QueryMode value for the frontend.
        """
        # 1. Rewrite ambiguous queries
        rewritten, was_rewritten = self.query_intel.rewrite(query)
        effective_query = rewritten if was_rewritten else query

        # 2. Classify + year-range detection
        mode = self.query_intel.classify(effective_query)
        fiscal_years = self.query_intel.extract_year_range(effective_query)

        # 3. Route by mode
        if mode == QueryMode.HELP:
            sys_p, usr_p, hits, rewr, mode_s = self._build_help_prompts(effective_query, was_rewritten, query)
        elif mode == QueryMode.DOCUMENT:
            sys_p, usr_p, hits, rewr, mode_s = self._build_document_prompts(project_id, effective_query, was_rewritten, query)
        elif mode == QueryMode.COMPARISON:
            sys_p, usr_p, hits, rewr, mode_s = self._build_comparison_prompts(project_id, effective_query, top_k, was_rewritten, query, fiscal_years=fiscal_years)
        else:
            # RETRIEVAL (default)
            sys_p, usr_p, hits, rewr, mode_s = self._build_retrieval_prompts(project_id, effective_query, top_k, was_rewritten, query, fiscal_years=fiscal_years)

        # 4+5. Assemble prefix in Blueprint §10.1 order:
        #   [MANDANT KONTEXT] → [KORREKTUREN] → [SYSTEM ANWEISUNG]
        ctx = self._context_card_block(project_id)
        corr = self._corrections_block(project_id, query)
        prefix = ""
        if ctx:
            prefix += ctx + "\n"
        if corr:
            prefix += corr + "\n"
        if prefix:
            sys_p = prefix + sys_p

        return sys_p, usr_p, hits, rewr, mode_s

    def _find_contradictions(self, hits: list[dict]) -> list[str]:
        label_values: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for h in hits:
            source = h.get("filename", "?")
            for label, value in _LABEL_VALUE_RE.findall(h.get("text", "")):
                label_values[label.lower()].append((value, source, label))
        lines = []
        for entries in label_values.values():
            distinct: dict[str, tuple[str, str]] = {}
            for value, source, original_label in entries:
                if value not in distinct:
                    distinct[value] = (source, original_label)
            if len(distinct) >= 2:
                items = list(distinct.items())
                val1, (src1, lbl) = items[0]
                val2, (src2, _) = items[1]
                lines.append(f"{lbl}: {val1} (Quelle: {src1}) vs {val2} (Quelle: {src2})")
        return lines

    def _build_retrieval_prompts(
        self, project_id: str, query: str, top_k: int,
        was_rewritten: bool, original_query: str,
        fiscal_years: list[str] | None = None,
    ) -> tuple[str, str, list[dict], str | None, str | None]:
        hits = self.knowledge.search(project_id=project_id, query=query, top_k=top_k, fiscal_years=fiscal_years)
        if hits and all(h["score"] < settings.min_retrieval_score for h in hits):
            hits = []
        if hits and settings.enable_reranker:
            hits = self._rerank_hits(hits, query)
        if not hits:
            system_prompt = "Du bist ein hilfreicher Assistent."
            user_prompt = (
                "Für diese Anfrage wurden keine ausreichend relevanten Dokumente gefunden. "
                "Teile dem Nutzer mit, dass keine passende Antwort in den Dokumenten gefunden wurde, "
                "und empfehle zu prüfen, ob die richtigen Dateien hochgeladen wurden."
            )
            return system_prompt, user_prompt, [], original_query if was_rewritten else None, "RETRIEVAL"
        timeline_instruction = (
            f" Sortiere Ergebnisse chronologisch nach Steuerjahr ({', '.join(fiscal_years)})."
            if fiscal_years else ""
        )
        system_prompt = (
            "Antworte IMMER auf Deutsch. Verwende niemals Englisch in deinen Antworten.\n"
            "You are a helpful research assistant. Answer questions using ONLY the provided "
            "document context. Always cite your sources by mentioning the filename. "
            "If the context doesn't contain the answer, say so clearly. "
            f"Be concise and accurate.{timeline_instruction}"
            "\n--- GERMAN TAX DOMAIN RULES ---\n"
            "\nLANGUAGE:\nAntworte ausschließlich auf Deutsch. Verwende deutsche Steuerfachbegriffe.\n"
            "Mische niemals Deutsch und Englisch im selben Satz, außer bei zitierten Dokumentbezeichnungen.\n"
            "\nTERMINOLOGY GUARDRAIL:\n"
            "Never construct a new German compound word not present in the retrieved chunks or glossary below.\n"
            "If you do not recognise a tax term, say: 'Dieser Begriff ist mir nicht bekannt. Bitte prüfen Sie das Dokument direkt.'\n"
            "FORBIDDEN USAGES: KST = Kommunalsteuer (WRONG — KST = Körperschaftsteuer). Solidumsatzsteuer (does not exist). Gesamtsteuerbemesseneseinkomms (does not exist).\n"
            "\nBALANCE SHEET INFERENCE:\n"
            "A non-zero balance sheet entry under a category is direct evidence the company holds that asset.\n"
            "Grundstück / Grundstücke under Anlagevermögen = company owns real estate. State this explicitly and cite the value.\n"
            "Rückstellung = provision. Always specify which tax type: KSt-Rückstellung, GewSt-Rückstellung, etc.\n"
            "\nCONTRADICTION DETECTION:\n"
            "If the same label appears in multiple retrieved chunks with different values, list ALL occurrences with page number and context.\n"
            "Never silently pick one value. Always flag the discrepancy to the user.\n"
            "\nNOT FOUND PROTOCOL:\n"
            "Before saying a term is not found, check all synonyms in the glossary below.\n"
            "If still not found, say: 'Der Begriff [X] wurde im Dokument nicht gefunden. Synonyme [Y, Z] wurden ebenfalls geprüft.'\n"
            "Never say nicht gefunden without having checked at least 2 synonyms.\n"
            "\nGLOSSARY — USE THESE TERMS ONLY:\n"
            "KSt / Körperschaftsteuer = corporate income tax (national).\n"
            "GewSt / Gewerbesteuer = trade tax (municipal).\n"
            "SolZ / Solidaritätszuschlag = solidarity surcharge.\n"
            "Vorauszahlungen = quarterly advance tax prepayments. Synonyms: prepayments, quarterly payments, advance payments.\n"
            "Rückstellung = provision / liability reserve. Specify type: KSt-Rückstellung or GewSt-Rückstellung.\n"
            "zu versteuerndes Einkommen (zvE) = taxable income.\n"
            "Organschaft = German tax consolidation group. Organträger = parent. Organgesellschaft = subsidiary.\n"
            "Hebesatz = Gewerbesteuer multiplier per municipality.\n"
            "Betriebsprüfung (BP) = tax audit by Finanzamt. Result = Betriebsprüfungsbericht.\n"
            "Grundstück / Grundstücke = real estate / land. Non-zero balance sheet entry = company owns real estate.\n"
            "Anlagevermögen = fixed assets. Umlaufvermögen = current assets.\n"
            "Hinzurechnung = add-back to trade tax base. Kürzung = deduction from trade tax base.\n"
        )
        context = self.context_engine.build_context(
            chunks=hits, query=query, history=[], system_prompt=system_prompt
        )
        user_prompt = (
            f"DOCUMENT CONTEXT:\n{context['docs']}\n\n"
            f"CONVERSATION HISTORY:\n{context['history']}\n\n"
            f"Question: {query}"
        )
        contradictions = self._find_contradictions(hits)
        if contradictions:
            warning = (
                "ACHTUNG — Widersprüchliche Werte gefunden:\n"
                + "\n".join(contradictions)
                + "\nNenne alle Vorkommen in deiner Antwort.\n\n"
            )
            user_prompt = warning + user_prompt
        return system_prompt, user_prompt, hits, original_query if was_rewritten else None, "RETRIEVAL"

    def _build_document_prompts(
        self, project_id: str, query: str,
        was_rewritten: bool, original_query: str
    ) -> tuple[str, str, list[dict], str | None, str | None]:
        hits = self.knowledge.get_summary_chunks(project_id)
        if not hits:
            # Fall back to normal retrieval if no summaries exist yet
            return self._build_retrieval_prompts(project_id, query, 5, was_rewritten, original_query)
        system_prompt = (
            "Antworte IMMER auf Deutsch. Verwende niemals Englisch in deinen Antworten.\n"
            "You are a helpful document analyst. Below are pre-built summaries of the documents "
            "in this workspace. Provide a coherent, structured overview. "
            "Group information by document where relevant. "
            "Mention each source document by filename."
        )
        docs_block = "\n\n---\n\n".join(
            f"[{h['filename']}]\n{h['text']}" for h in hits
        )
        user_prompt = f"DOCUMENT SUMMARIES:\n{docs_block}\n\nRequest: {query}"
        return system_prompt, user_prompt, hits, original_query if was_rewritten else None, "DOCUMENT"

    def _build_comparison_prompts(
        self, project_id: str, query: str, top_k: int,
        was_rewritten: bool, original_query: str,
        fiscal_years: list[str] | None = None,
    ) -> tuple[str, str, list[dict], str | None, str | None]:
        hits = self.knowledge.search(project_id=project_id, query=query, top_k=top_k, fiscal_years=fiscal_years)
        if hits and all(h["score"] < settings.min_retrieval_score for h in hits):
            hits = []
        if hits and settings.enable_reranker:
            hits = self._rerank_hits(hits, query)
        if not hits:
            system_prompt = "Antworte IMMER auf Deutsch. Verwende niemals Englisch in deinen Antworten.\nYou are a helpful assistant."
            user_prompt = (
                f"The user asked: {query}\n\n"
                "No relevant documents were found. Suggest the user use the Compare tab "
                "to select two specific documents for a structured deviation analysis."
            )
            return system_prompt, user_prompt, [], original_query if was_rewritten else None, "COMPARISON"
        system_prompt = (
            "Antworte IMMER auf Deutsch. Verwende niemals Englisch in deinen Antworten.\n"
            "You are a precise document analyst. The user wants to compare or find differences. "
            "Answer using ONLY the provided document context. "
            "Highlight differences, changed values, and structural deviations. "
            "For a full side-by-side deviation report, suggest the user use the Compare tab. "
            "Always cite your sources by filename."
        )
        context = self.context_engine.build_context(
            chunks=hits, query=query, history=[], system_prompt=system_prompt
        )
        user_prompt = (
            f"DOCUMENT CONTEXT:\n{context['docs']}\n\n"
            f"CONVERSATION HISTORY:\n{context['history']}\n\n"
            f"Comparison request: {query}"
        )
        return system_prompt, user_prompt, hits, original_query if was_rewritten else None, "COMPARISON"

    def _build_help_prompts(
        self, query: str, was_rewritten: bool, original_query: str
    ) -> tuple[str, str, list[dict], str | None, str | None]:
        if self.help_kb:
            answer_text = self.help_kb.query(query)
        else:
            answer_text = "Please refer to the application documentation for help with this question."
        system_prompt = (
            "Antworte IMMER auf Deutsch. Verwende niemals Englisch in deinen Antworten.\n"
            "You are a helpful application assistant. Answer the user's question about how to use "
            "the RAG Workstation application. Be friendly and concise. "
            "Use the provided FAQ answer as your source."
        )
        user_prompt = f"FAQ ANSWER:\n{answer_text}\n\nUser question: {query}"
        return system_prompt, user_prompt, [], original_query if was_rewritten else None, "HELP"

    def answer(self, project_id: str, query: str, top_k: int = 5) -> dict:
        system_prompt, user_prompt, hits, rewritten_from, mode = self._build_prompts(project_id, query, top_k)
        answer = self.chat.generate(system_prompt=system_prompt, user_prompt=user_prompt)
        self.context_engine.remember(query, answer[:400])
        self._write_audit(project_id, query, hits)
        write_turn(project_id, query, answer, mode)
        result = {
            "answer": answer,
            "mode": mode,
            "sources": [
                {
                    "filename": h["filename"],
                    "source_path": h.get("source_path", ""),
                    "score": h["score"],
                    "text": h["text"][:300],
                    "page_number": h.get("page_number", -1),
                    "doc_category": h.get("doc_category", ""),
                    "fiscal_year": h.get("fiscal_year", ""),
                    "client_id": h.get("client_id", ""),
                }
                for h in hits
            ],
        }
        if rewritten_from:
            result["rewritten_from"] = rewritten_from
        return result

    def _rerank_hits(self, hits: list[dict], query: str) -> list[dict]:
        """Re-rank retrieved chunks by intent match using qwen2.5:14b (S-05).
        Returns hits in re-ranked order. Falls back to original order on any error.
        """
        if not hits:
            return hits
        numbered = "\n".join(f"{i + 1}. {h['text'][:300]}" for i, h in enumerate(hits))
        prompt = (
            "Du bist ein Retrieval-Ranker für Steuerberatungs-Dokumente. "
            "Gegeben: eine Nutzeranfrage und eine Liste von Textabschnitten. "
            "Ordne die Abschnitte nach ihrer Relevanz für die Anfrage. "
            "Antworte NUR mit einer kommagetrennten Liste der Abschnitt-Nummern, "
            "vom relevantesten zum wenigsten relevanten. Keine Erklärung.\n\n"
            f"Anfrage: {query}\n\n"
            f"Abschnitte:\n{numbered}"
        )
        try:
            response = self.chat.generate(
                system_prompt="Du bist ein Retrieval-Ranker. Antworte NUR mit Zahlen.",
                user_prompt=prompt,
            )
            nums = [int(n) - 1 for n in re.findall(r'\d+', response)]
            seen: set[int] = set()
            reordered: list[dict] = []
            for idx in nums:
                if 0 <= idx < len(hits) and idx not in seen:
                    reordered.append(hits[idx])
                    seen.add(idx)
            # append any hits the LLM omitted
            for i, h in enumerate(hits):
                if i not in seen:
                    reordered.append(h)
            return reordered
        except Exception:
            return hits

    def _select_figures(self, hits: list[dict], answer: str, project_id: str) -> list[str]:
        """Use the LLM to select up to 3 relevant figures from candidate paths in retrieved chunks."""
        candidates: list[str] = []
        seen: set[str] = set()
        for hit in hits:
            fps = hit.get("figure_paths", "")
            if not fps:
                continue
            for fp in fps.split(","):
                fp = fp.strip()
                if fp and fp not in seen:
                    seen.add(fp)
                    candidates.append(fp)
                    if len(candidates) >= 10:
                        break
            if len(candidates) >= 10:
                break

        if not candidates:
            return []

        lines = "\n".join(f"{i + 1}. {fp}" for i, fp in enumerate(candidates))
        prompt = (
            f"Die folgende Antwort wurde aus Dokumenten generiert:\n{answer[:500]}\n\n"
            f"Verfügbare Abbildungen (Pfade):\n{lines}\n\n"
            "Wähle maximal 3 Abbildungen aus, die für diese Antwort relevant sind. "
            "Antworte NUR mit den Nummern, kommagetrennt (z.B.: 1,3). "
            "Falls keine Abbildung relevant ist, antworte mit: keine"
        )
        try:
            response = self.chat.generate(
                system_prompt="Du hilfst beim Auswählen relevanter Abbildungen.",
                user_prompt=prompt,
            )
            if "keine" in response.lower():
                return []
            nums = re.findall(r'\d+', response)
            selected: list[str] = []
            for n in nums[:3]:
                idx = int(n) - 1
                if 0 <= idx < len(candidates):
                    selected.append(candidates[idx])
            return selected
        except Exception:
            return []

    def stream_answer(self, project_id: str, query: str, top_k: int = 5) -> Generator[str, None, None]:
        system_prompt, user_prompt, hits, rewritten_from, mode = self._build_prompts(project_id, query, top_k)
        sources = [
            {
                "filename": h["filename"],
                "source_path": h.get("source_path", ""),
                "score": h["score"],
                "text": h["text"][:300],
                "page_number": h.get("page_number", -1),
                "doc_category": h.get("doc_category", ""),
                "fiscal_year": h.get("fiscal_year", ""),
                "client_id": h.get("client_id", ""),
            }
            for h in hits
        ]
        if rewritten_from:
            yield f"__REWRITE__{rewritten_from}|{query}\n"
        yield f"__SOURCES__{json.dumps(sources)}\n"
        full_answer = ''
        for token in self.chat.stream(system_prompt=system_prompt, user_prompt=user_prompt):
            full_answer += token
            yield token
        self.context_engine.remember(query, full_answer[:400])
        self._write_audit(project_id, query, hits)
        write_turn(project_id, query, full_answer, mode)
        figures = self._select_figures(hits, full_answer, project_id)
        if figures:
            yield f"__FIGURES__{json.dumps(figures)}\n"

    def _build_deviation_prompt(
        self,
        project_id: str,
        document_id_a: str,
        document_id_b: str,
        label_a: str,
        label_b: str,
    ) -> tuple[str, str]:
        chunks_a = self.knowledge.get_document_chunks(project_id, document_id_a)
        chunks_b = self.knowledge.get_document_chunks(project_id, document_id_b)
        if not chunks_a:
            raise ValueError(f"No chunks found for document {document_id_a}")
        if not chunks_b:
            raise ValueError(f"No chunks found for document {document_id_b}")

        _BUDGET = 6000
        selected_a, used_a = [], 0
        for chunk in chunks_a:
            t = len(chunk) // 3
            if used_a + t > _BUDGET:
                break
            selected_a.append(chunk); used_a += t
        selected_b, used_b = [], 0
        for chunk in chunks_b:
            t = len(chunk) // 3
            if used_b + t > _BUDGET:
                break
            selected_b.append(chunk); used_b += t
        text_a = "\n\n".join(selected_a)
        text_b = "\n\n".join(selected_b)

        system_prompt = (
            "Du bist ein präziser Dokumentenanalyst. Deine Aufgabe ist es, "
            "zwei Dokumente zu vergleichen und konkrete Abweichungen zu identifizieren.\n\n"
            "Fokussiere dich auf:\n"
            "1. Numerische Unterschiede (Beträge, Steuersätze, Summen)\n"
            "2. Strukturelle Änderungen (neue Abschnitte, fehlende Punkte)\n"
            "3. Inhaltliche Abweichungen (geänderte Formulierungen bei wichtigen Aussagen)\n\n"
            "Format deiner Antwort:\n"
            "- Beginne mit einer kurzen Zusammenfassung (2-3 Sätze)\n"
            "- Liste dann konkrete Abweichungen als nummerierte Punkte\n"
            "- Markiere kritische Abweichungen mit [KRITISCH]\n"
            "- Markiere erklärungswürdige Punkte mit [PRÜFEN]\n"
            "- Schließe mit einer Einschätzung: Sind die Abweichungen plausibel oder auffällig?\n\n"
            "Sei präzise. Keine allgemeinen Aussagen. Nur konkrete, belegbare Unterschiede."
        )
        user_prompt = (
            f"DOKUMENT A ({label_a}):\n{text_a}\n\n---\n\n"
            f"DOKUMENT B ({label_b}):\n{text_b}\n\n---\n\n"
            "Vergleiche diese beiden Dokumente und liste alle bedeutenden Abweichungen auf. "
            "Wenn Zahlen vorhanden sind: nenne die genauen Werte aus beiden Dokumenten. "
            "Wenn etwas fehlt oder neu hinzugekommen ist: weise explizit darauf hin."
        )
        return system_prompt, user_prompt

    def deviation_report(
        self,
        project_id: str,
        document_id_a: str,
        document_id_b: str,
        label_a: str = "Vorjahr",
        label_b: str = "Aktuelles Jahr",
    ) -> dict:
        system_prompt, user_prompt = self._build_deviation_prompt(
            project_id, document_id_a, document_id_b, label_a, label_b
        )
        answer = self.chat.generate(system_prompt=system_prompt, user_prompt=user_prompt)
        self._write_audit(project_id, f"[DEVIATION] {label_a} vs {label_b}", [])
        return {"report": answer, "label_a": label_a, "label_b": label_b}

    def stream_deviation_report(
        self,
        project_id: str,
        document_id_a: str,
        document_id_b: str,
        label_a: str = "Vorjahr",
        label_b: str = "Aktuelles Jahr",
    ) -> Generator[str, None, None]:
        system_prompt, user_prompt = self._build_deviation_prompt(
            project_id, document_id_a, document_id_b, label_a, label_b
        )
        yield f"__DEVIATION_HEADER__{label_a}|{label_b}\n"
        for token in self.chat.stream(system_prompt=system_prompt, user_prompt=user_prompt):
            yield token
        self._write_audit(project_id, f"[DEVIATION] {label_a} vs {label_b}", [])
