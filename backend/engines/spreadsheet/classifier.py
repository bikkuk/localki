"""
query_classifier.py

Classifies German workbook questions into routing categories for LocalKI.
The classifier stays local-only and uses Ollama for intent classification.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading

from .engine_config import get_num_ctx, get_ollama_model, get_ollama_url
from langchain_core.prompts import PromptTemplate
from langchain_ollama import OllamaLLM as Ollama

from app.core.ollama_guard import reasoning_kwargs


VALID_ROUTES = {
    "SQL_LOOKUP",
    "SQL_AGGREGATION",
    "FORMULA_EXPLANATION",
    "WORKBOOK_OVERVIEW",
    "SHEET_NAVIGATION",
    "EXPLAIN_FIGURE",
    "DISCREPANCY",
    "PERIOD_COMPARISON",
    "RAG_SYNTHESIS",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("query_classifier")
_ollama_clients: dict[tuple[str, float, int], Ollama] = {}
_ollama_clients_lock = threading.Lock()

CELL_REF_RE = re.compile(r"\b[A-Z]{1,3}\d{1,7}\b")
YEAR_RE = re.compile(r"\b(20\d{2}|19\d{2})\b")
QUARTER_RE = re.compile(r"\b(q[1-4]|quartal\s*[1-4]|quarter\s*[1-4])\b", re.IGNORECASE)


def get_classifier_llm() -> Ollama:
    """Return the local Ollama model used for intent classification."""
    key = (get_ollama_model(), 0.0, 512, get_num_ctx())
    client = _ollama_clients.get(key)
    if client is None:
        with _ollama_clients_lock:
            client = _ollama_clients.get(key)
            if client is None:
                client = Ollama(
                    base_url=get_ollama_url(),
                    model=key[0],
                    temperature=key[1],
                    num_predict=key[2],
                    num_ctx=key[3],
                    **reasoning_kwargs(),
                )
                _ollama_clients[key] = client
    return client


def get_clarification_llm() -> Ollama:
    """Return the local Ollama model used for clarification questions."""
    key = (get_ollama_model(), 0.1, 256, get_num_ctx())
    client = _ollama_clients.get(key)
    if client is None:
        with _ollama_clients_lock:
            client = _ollama_clients.get(key)
            if client is None:
                client = Ollama(
                    base_url=get_ollama_url(),
                    model=key[0],
                    temperature=key[1],
                    num_predict=key[2],
                    num_ctx=key[3],
                    **reasoning_kwargs(),
                )
                _ollama_clients[key] = client
    return client


CLASSIFICATION_SYSTEM = (
    "Du bist ein Routing-Agent fuer ein lokales Steuerberater-KI-System.\n"
    "Ordne die Nutzerfrage genau einer Route zu.\n\n"
    "Routen:\n"
    "- SQL_LOOKUP: konkreter Einzelwert, bestimmter Betrag, benannter Datenpunkt.\n"
    "- SQL_AGGREGATION: Summe, Durchschnitt, Total, Minimum, Maximum oder Berechnung ueber mehrere Zeilen.\n"
    "- FORMULA_EXPLANATION: Erklaerung einer Formel, Zellreferenz oder Herleitung eines Zellwerts.\n"
    "- WORKBOOK_OVERVIEW: Gesamtueberblick ueber die Datei oder die wichtigsten Inhalte.\n"
    "- SHEET_NAVIGATION: Frage nach Blattliste, Tabs, Aufbau oder wo etwas zu finden ist.\n"
    "- EXPLAIN_FIGURE: Erklaerung einer Kennzahl oder woher ein Wert kommt.\n"
    "- DISCREPANCY: Suche nach Widerspruechen, Inkonsistenzen oder Abweichungen.\n"
    "- PERIOD_COMPARISON: Vergleich zwischen Jahren, Quartalen, Perioden oder Versionen.\n"
    "- RAG_SYNTHESIS: offene inhaltliche Frage, semantische Suche oder allgemeine Dokumentenanalyse.\n\n"
    "Gib ausserdem an:\n"
    "- ob numerische Elemente vorhanden sind\n"
    "- ob die Frage eine kurze Rueckfrage braucht\n\n"
    "Antworte nur als JSON mit diesen Feldern:\n"
    "- route\n"
    "- confidence\n"
    "- has_numeric_element\n"
    "- needs_clarification\n"
    "- reasoning\n"
)

CLASSIFICATION_TEMPLATE = PromptTemplate(
    input_variables=["question"],
    template=(
        f"{CLASSIFICATION_SYSTEM}\n\n"
        "Frage: {question}\n\n"
        "JSON:"
    ),
)

CLARIFICATION_SYSTEM = (
    "Du bist ein hoeflicher Assistent fuer deutsche Steuerberater. "
    "Die Frage ist zu unklar fuer eine sichere Bearbeitung. "
    "Stelle eine kurze, praezise Rueckfrage auf Deutsch. "
    "Maximal 2 Saetze. Keine Begruessung."
)

CLARIFICATION_TEMPLATE = PromptTemplate(
    input_variables=["question", "route", "reasoning"],
    template=(
        f"{CLARIFICATION_SYSTEM}\n\n"
        "Frage: {question}\n"
        "Vermutete Route: {route}\n"
        "Begruendung: {reasoning}\n\n"
        "Rueckfrage:"
    ),
)


def _normalize_text(text: str) -> str:
    """Normalize German text into a simple ASCII-friendly form."""
    normalized = str(text).casefold()
    replacements = {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "ß": "ss",
    }
    for source, target in replacements.items():
        normalized = normalized.replace(source, target)
    return normalized


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    """Return True when any keyword is contained in the normalized text."""
    return any(keyword in text for keyword in keywords)


def _rule_based_classification(question: str) -> dict | None:
    """Handle obvious workbook intents deterministically before calling the LLM."""
    normalized = _normalize_text(question)
    has_cell_reference = bool(CELL_REF_RE.search(question))
    has_year = bool(YEAR_RE.search(normalized))
    has_quarter = bool(QUARTER_RE.search(normalized))

    navigation_keywords = (
        "alle tabs",
        "alle blaetter",
        "alle blatt",
        "sheet liste",
        "sheetlist",
        "tabs auflisten",
        "tabs oeffnen",
        "tabs öffnen",
        "blattliste",
        "blatt liste",
        "welche tabs",
        "welche blaetter",
        "welche blatter",
        "welche sheets",
        "wo finde ich",
        "in welchem blatt",
        "in welchem tab",
    )
    overview_keywords = (
        "ueberblick",
        "uberblick",
        "gesamtueberblick",
        "gesamtuberblick",
        "zusammenfassung",
        "worum geht",
        "was zeigt mir",
        "was zeigen mir",
        "was sollen mir",
        "worum geht es",
        "hauptinhalt",
        "worum handeln",
    )
    formula_keywords = (
        "formel",
        "zelle",
        "zellreferenz",
        "excel-formel",
        "excel formel",
        "berechnungslogik",
        "rechenweg",
        "herleitung",
    )
    explain_keywords = (
        "wie kommt",
        "woher kommt",
        "wie entsteht",
        "warum ist",
        "warum steht",
        "zustande",
        "zustande kommt",
    )
    discrepancy_keywords = (
        "abweichung",
        "abweichungen",
        "inkonsistenz",
        "inkonsistenz",
        "inkonsistenzen",
        "widerspruch",
        "widersprueche",
        "widerspruche",
        "stimmt das",
        "passt das",
        "unterschied zwischen",
        "weicht ab",
    )
    comparison_keywords = (
        "vergleiche",
        "vergleich",
        "gegenueber",
        "gegenuber",
        "versus",
        "vs.",
        "vs ",
        "delta",
        "veraenderung",
        "veraenderungen",
        "veraendert",
        "entwicklung",
    )
    aggregation_keywords = (
        "summe",
        "gesamt",
        "insgesamt",
        "total",
        "durchschnitt",
        "average",
        "mittelwert",
        "minimum",
        "maximum",
        "min ",
        "max ",
        "gesamtwert",
        "addiere",
        "aggregation",
    )
    lookup_keywords = (
        "wie hoch",
        "wieviel",
        "wie viel",
        "welcher betrag",
        "welche zahl",
        "welcher wert",
        "welche kennzahl",
        "wie lautet",
        "gewinn",
        "profit",
        "umsatz",
        "steuer",
        "tax",
        "einnahmen",
        "ergebnis",
        "aufwand",
        "betrag",
        "income",
        "expense",
        "asset",
        "liability",
        "loss",
    )

    if _contains_any(normalized, navigation_keywords):
        return {
            "route": "SHEET_NAVIGATION",
            "confidence": 0.98,
            "has_numeric_element": False,
            "clarification_needed": False,
            "clarification_question": None,
            "reasoning": "Deterministic routing: sheet navigation intent matched workbook tab keywords.",
        }

    if _contains_any(normalized, overview_keywords) and not _contains_any(normalized, lookup_keywords):
        return {
            "route": "WORKBOOK_OVERVIEW",
            "confidence": 0.96,
            "has_numeric_element": False,
            "clarification_needed": False,
            "clarification_question": None,
            "reasoning": "Deterministic routing: workbook overview intent matched broad summary keywords.",
        }

    if has_cell_reference or _contains_any(normalized, formula_keywords):
        needs_clarification = not has_cell_reference and not _contains_any(
            normalized,
            ("welche formel", "wie wird", "wie berechnet", "herleitung", "rechenweg"),
        )
        return {
            "route": "FORMULA_EXPLANATION",
            "confidence": 0.96 if has_cell_reference else 0.88,
            "has_numeric_element": has_cell_reference or has_year or has_quarter,
            "clarification_needed": needs_clarification,
            "clarification_question": None,
            "reasoning": "Deterministic routing: formula explanation matched cell reference or formula-specific language.",
        }

    if _contains_any(normalized, discrepancy_keywords):
        return {
            "route": "DISCREPANCY",
            "confidence": 0.92,
            "has_numeric_element": has_year or has_quarter,
            "clarification_needed": False,
            "clarification_question": None,
            "reasoning": "Deterministic routing: discrepancy intent matched inconsistency language.",
        }

    if _contains_any(normalized, comparison_keywords) and (has_year or has_quarter):
        return {
            "route": "PERIOD_COMPARISON",
            "confidence": 0.94,
            "has_numeric_element": True,
            "clarification_needed": False,
            "clarification_question": None,
            "reasoning": "Deterministic routing: period comparison intent matched comparison language plus time markers.",
        }

    if _contains_any(normalized, explain_keywords):
        return {
            "route": "EXPLAIN_FIGURE",
            "confidence": 0.90,
            "has_numeric_element": _contains_any(normalized, lookup_keywords) or has_year or has_quarter,
            "clarification_needed": False,
            "clarification_question": None,
            "reasoning": "Deterministic routing: explain-figure intent matched causal language about a value.",
        }

    if _contains_any(normalized, aggregation_keywords):
        return {
            "route": "SQL_AGGREGATION",
            "confidence": 0.93,
            "has_numeric_element": True,
            "clarification_needed": False,
            "clarification_question": None,
            "reasoning": "Deterministic routing: aggregation intent matched total or summary keywords.",
        }

    if _contains_any(normalized, lookup_keywords):
        return {
            "route": "SQL_LOOKUP",
            "confidence": 0.90,
            "has_numeric_element": True,
            "clarification_needed": False,
            "clarification_question": None,
            "reasoning": "Deterministic routing: numeric lookup intent matched financial value keywords.",
        }

    return None


def _parse_classification_response(raw: str) -> dict:
    """Parse the model response and extract the first JSON object."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)

    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if match:
        cleaned = match.group(0)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        logger.warning("JSON-Parsing fehlgeschlagen fuer Antwort: %s", raw[:200])
        return {}


def _validate_classification(parsed: dict) -> dict:
    """Normalize the model output into a stable result shape."""
    route = str(parsed.get("route", "RAG_SYNTHESIS")).strip().upper()
    confidence = parsed.get("confidence", 0.5)
    numeric = parsed.get("has_numeric_element", False)
    needs_clarification = parsed.get("needs_clarification", False)

    try:
        confidence_value = max(0.0, min(1.0, float(confidence)))
    except (TypeError, ValueError):
        confidence_value = 0.5

    if route not in VALID_ROUTES:
        logger.warning("Ungueltige Route '%s' - Fallback auf RAG_SYNTHESIS", route)
        route = "RAG_SYNTHESIS"
        confidence_value = min(confidence_value, 0.5)

    if isinstance(numeric, str):
        numeric = numeric.lower() in {"true", "1", "ja", "yes"}
    else:
        numeric = bool(numeric)

    if isinstance(needs_clarification, str):
        needs_clarification = needs_clarification.lower() in {"true", "1", "ja", "yes"}
    else:
        needs_clarification = bool(needs_clarification)

    return {
        "route": route,
        "confidence": confidence_value,
        "has_numeric_element": numeric,
        "clarification_needed": needs_clarification,
        "clarification_question": None,
        "reasoning": str(parsed.get("reasoning", "No reasoning provided.")),
    }


def _apply_rule_overrides(question: str, result: dict) -> dict:
    """Correct common misroutes from the LLM with deterministic safety checks."""
    normalized = _normalize_text(question)
    has_cell_reference = bool(CELL_REF_RE.search(question))
    has_formula_words = _contains_any(
        normalized,
        ("formel", "zelle", "zellreferenz", "herleitung", "rechenweg"),
    )
    has_lookup_words = _contains_any(
        normalized,
        ("gewinn", "profit", "umsatz", "steuer", "wie hoch", "wieviel", "wie viel", "wert", "betrag"),
    )
    has_navigation_words = _contains_any(
        normalized,
        ("tabs", "blaetter", "blatter", "blattliste", "sheet", "wo finde ich", "in welchem blatt"),
    )
    has_overview_words = _contains_any(
        normalized,
        ("ueberblick", "uberblick", "zusammenfassung", "was zeigt mir", "was sollen mir", "worum geht"),
    )

    if result["route"] == "FORMULA_EXPLANATION" and not (has_cell_reference or has_formula_words) and has_lookup_words:
        result["route"] = "SQL_LOOKUP"
        result["confidence"] = max(result["confidence"], 0.82)
        result["has_numeric_element"] = True
        result["clarification_needed"] = False
        result["clarification_question"] = None
        result["reasoning"] = (
            result["reasoning"]
            + " Override: financial lookup language without cell/formula markers should use SQL_LOOKUP."
        )

    if result["route"] == "RAG_SYNTHESIS" and has_navigation_words:
        result["route"] = "SHEET_NAVIGATION"
        result["confidence"] = max(result["confidence"], 0.82)
        result["reasoning"] = (
            result["reasoning"]
            + " Override: workbook tab or location language should use SHEET_NAVIGATION."
        )

    if result["route"] == "RAG_SYNTHESIS" and has_overview_words:
        result["route"] = "WORKBOOK_OVERVIEW"
        result["confidence"] = max(result["confidence"], 0.82)
        result["reasoning"] = (
            result["reasoning"]
            + " Override: broad workbook-summary language should use WORKBOOK_OVERVIEW."
        )

    return result


def classify_query(question: str) -> dict:
    """
    Classify a German question into the LocalKI routing taxonomy.
    """
    if not question or not question.strip():
        return {
            "route": "RAG_SYNTHESIS",
            "confidence": 0.0,
            "has_numeric_element": False,
            "clarification_needed": True,
            "clarification_question": "Bitte stellen Sie eine Frage zu Ihren Excel-Dokumenten.",
            "reasoning": "Empty question received.",
        }

    rule_based = _rule_based_classification(question)
    if rule_based is not None:
        logger.info(
            "Klassifikation (regelbasiert): route=%s, confidence=%.2f, numeric=%s, clarification=%s",
            rule_based["route"],
            rule_based["confidence"],
            rule_based["has_numeric_element"],
            rule_based["clarification_needed"],
        )
        result = rule_based
    else:
        try:
            llm = get_classifier_llm()
            raw_response = llm.invoke(CLASSIFICATION_TEMPLATE.format(question=question))
            result = _validate_classification(_parse_classification_response(raw_response))
            result = _apply_rule_overrides(question, result)
        except Exception as exc:
            logger.warning("Ollama nicht erreichbar oder Fehler: %s - Fallback auf RAG_SYNTHESIS", exc)
            return {
                "route": "RAG_SYNTHESIS",
                "confidence": 0.5,
                "has_numeric_element": False,
                "clarification_needed": False,
                "clarification_question": None,
                "reasoning": f"Ollama error - falling back to RAG: {exc}",
            }

    if result["confidence"] < 0.65:
        result["clarification_needed"] = True

    if result["clarification_needed"]:
        try:
            clarification = get_clarification_llm().invoke(
                CLARIFICATION_TEMPLATE.format(
                    question=question,
                    route=result["route"],
                    reasoning=result["reasoning"],
                )
            )
            result["clarification_question"] = clarification.strip()
        except Exception as exc:
            logger.warning("Rueckfrage-Generierung fehlgeschlagen: %s", exc)
            result["clarification_question"] = (
                "Koennten Sie Ihre Frage bitte etwas genauer formulieren?"
            )

    logger.info(
        "Klassifikation: route=%s, confidence=%.2f, numeric=%s, clarification=%s",
        result["route"],
        result["confidence"],
        result["has_numeric_element"],
        result["clarification_needed"],
    )
    return result


TEST_QUESTIONS = [
    ("Was ist der Gewinn 2023?", "SQL_LOOKUP"),
    ("Was fuer einen Gewinn erzielt Kodak denn?", "SQL_LOOKUP"),
    ("Wie hoch ist die Gesamtsteuerbelastung?", "SQL_AGGREGATION"),
    ("Was berechnet Zelle D14 in Blatt Summary?", "FORMULA_EXPLANATION"),
    ("Was zeigt mir diese Datei insgesamt?", "WORKBOOK_OVERVIEW"),
    ("Kannst du alle Tabs in dem Excel-Dokument auflisten?", "SHEET_NAVIGATION"),
    ("Wie kommt der Steuerwert im Summary-Blatt zustande?", "EXPLAIN_FIGURE"),
    ("Gibt es Inkonsistenzen zwischen Summary und Journal?", "DISCREPANCY"),
    ("Vergleiche 2019 PTR mit 2020 PTR.", "PERIOD_COMPARISON"),
    ("Steht etwas zum Thema discrete items in den Dokumenten?", "RAG_SYNTHESIS"),
]


def run_test_suite() -> None:
    """Run a basic CLI test suite for the classifier."""
    print("=" * 70)
    print("QUERY CLASSIFIER - TESTSUITE")
    print("=" * 70)

    correct = 0
    for question, expected in TEST_QUESTIONS:
        result = classify_query(question)
        ok = result["route"] == expected
        correct += int(ok)
        print(f"\nFrage:      {question}")
        print(f"Erwartet:   {expected}")
        print(f"Ergebnis:   {result['route']} ({result['confidence']:.2f}) {'OK' if ok else 'FAIL'}")
        print(f"Numerisch:  {result['has_numeric_element']}")
        if result["clarification_needed"]:
            print(f"Rueckfrage: {result['clarification_question']}")
        print(f"Reasoning:  {result['reasoning']}")

    print("\n" + "=" * 70)
    print(f"ERGEBNIS: {correct}/{len(TEST_QUESTIONS)} korrekt")
    print("=" * 70)


def main() -> None:
    """CLI entry point."""
    if len(sys.argv) < 2:
        run_test_suite()
        return

    question = " ".join(sys.argv[1:])
    result = classify_query(question)
    print(f"Route:           {result['route']}")
    print(f"Konfidenz:       {result['confidence']:.2f}")
    print(f"Numerisch:       {result['has_numeric_element']}")
    print(f"Rueckfrage noetig: {result['clarification_needed']}")
    if result["clarification_question"]:
        print(f"Rueckfrage:      {result['clarification_question']}")
    print(f"Begruendung:     {result['reasoning']}")


if __name__ == "__main__":
    main()
