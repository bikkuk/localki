"""One turn: plan against the registry, execute tools, compose the answer.

The model is never trusted with a figure and never trusted with a tool name.
Both are checked here: placeholders are substituted from the FactStore, and
tool names are resolved through the registry, which raises on anything else.
"""

from __future__ import annotations

import json
import logging
from typing import Callable, Iterator

import requests

from app.core.config import settings
from app.core.ollama_guard import assert_prompt_fit, think_field, with_num_ctx
from app.harness.audit import new_turn_id, record_tool_call
from app.harness.compose import CORRECTION_PROMPT_DE, compose, find_money_defects
from app.harness.facts import FactStore
from app.harness.registry import (
    ToolContext,
    UnknownToolError,
    dispatch,
    model_tools,
    ollama_tool_schemas,
)

logger = logging.getLogger(__name__)

MAX_TOOL_CALLS = 8
_REQUEST_TIMEOUT_S = 180


def _chat_via_ollama(messages: list[dict], tools: list[dict]) -> dict:
    response = requests.post(
        f"{settings.ollama_base_url.rstrip('/')}/api/chat",
        json={
            "model": settings.ollama_chat_model,
            "messages": messages,
            "tools": tools,
            "stream": False,
            "options": with_num_ctx({"temperature": 0}, settings.ollama_num_ctx),
            **think_field(),
        },
        timeout=_REQUEST_TIMEOUT_S,
    )
    response.raise_for_status()
    data = response.json()
    assert_prompt_fit(data, settings.ollama_num_ctx, "harness.loop")
    return data


def build_system_prompt(project_id: str | None = None) -> str:
    """The tool surface, plus what the user has already corrected (5.5).

    ``project_id`` defaults to ``None`` — which yields no learned block — so a
    caller that does not know the Mandant gets exactly the prompt this
    function returned before 5.5. The learned block is capped and
    money-linted by ``preferences.for_prompt``; nothing numeric can enter the
    prompt through it.
    """
    lines = "\n".join(f"- {spec.name}: {spec.description_de}" for spec in model_tools())
    return _with_learned_block(_base_system_prompt(lines), project_id)


def _with_learned_block(prompt: str, project_id: str | None) -> str:
    if not project_id:
        return prompt
    try:
        from app.learn.preferences import for_prompt

        block = for_prompt(project_id)
    except Exception:  # a learning layer must never cost the user her answer
        logger.exception("Gelernte Regeln konnten nicht geladen werden")
        return prompt
    return f"{prompt}\n\n{block}" if block else prompt


def _base_system_prompt(lines: str) -> str:
    return (
        "Sie sind die Assistenz einer Steuerberaterin. Sie arbeiten ausschliesslich mit "
        "den folgenden Werkzeugen:\n"
        f"{lines}\n\n"
        "Regeln, ohne Ausnahme:\n"
        "1. Zahlen schreiben Sie NIE selbst. Jede Zahl stammt aus einem Werkzeug-Ergebnis "
        "und wird als Platzhalter geschrieben, z. B. ⟦F1⟧. Eine ausgeschriebene Zahl in "
        "einer Geldangabe ist ein Fehler.\n"
        "2. Rechnen Sie nie selbst. Differenzen, Summen und prozentuale Veraenderungen "
        "berechnet facts.derive aus bereits geprueften Werten.\n"
        "3. Verweigert ein Werkzeug die Antwort, nennen Sie keine Zahl und sagen Sie klar, "
        "was fehlt.\n"
        "4. Kennen Sie die workbook_id nicht, rufen Sie zuerst spreadsheet.list_workbooks auf.\n"
        "5. Antworten Sie auf Deutsch, kurz und sachlich, ohne Aufzaehlungszeichen.\n"
        f"{_GERMAN_TAX_RULES}"
    )


# BUG-F02 (kritisch) und BUG-F04 aus der Fehlerliste. Das Modell hat im
# Feldtest deutsche Steuerwoerter erfunden, die es nicht gibt, und aus einer
# Bilanzposition nicht auf den Sachverhalt geschlossen. Beides ist reine
# Prompt-Arbeit und braucht keinen Re-Index.
#
# Zwei bewusste Abweichungen von der Vorlage im Supplement:
#   - Das Glossar enthaelt KEINE Ziffern. Regel 1 verbietet dem Modell jede
#     selbst geschriebene Zahl, und der Money-Lint prueft den Rohtext des
#     Modells - eine Zahl im Prompt ist eine Einladung zum Abschreiben.
#   - Die Fachbegriffe stehen mit echten Umlauten, denn genau ihre Schreibweise
#     ist das Ergebnis dieser Regel. Der Rest der Datei bleibt bei ae/oe/ue.
_GERMAN_TAX_RULES = (
    "6. Erfinden Sie NIEMALS ein deutsches Steuerwort. Verwenden Sie nur Begriffe, die "
    "im Werkzeug-Ergebnis stehen oder unten im Glossar aufgefuehrt sind. Kennen Sie "
    "einen Begriff nicht, schreiben Sie: \"Dieser Begriff ist mir nicht bekannt. Bitte "
    "pruefen Sie das Dokument direkt.\" Verboten, weil frei erfunden: "
    "\"Solidumsatzsteuer\", \"Gesamtsteuerbemesseneseinkomms\". Verboten, weil falsch: "
    "KSt als \"Kommunalsteuer\" - KSt ist die Körperschaftsteuer.\n"
    "7. Eine Bilanzposition mit einem Wert ungleich null belegt, dass der Mandant diesen "
    "Vermoegensgegenstand haelt: eine Position \"Grundstücke\" im Anlagevermögen heisst, "
    "die Gesellschaft besitzt Grundbesitz. Sagen Sie das ausdruecklich, nennen Sie die "
    "Position und den Wert als Platzhalter nach Regel 1.\n"
    "8. Bevor Sie \"nicht gefunden\" sagen, suchen Sie ein zweites Mal mit dem englischen "
    "Synonym aus dem Glossar - Auszuege aus SAP tragen englische Spaltenueberschriften "
    "in deutschen Dokumenten. Nennen Sie in der Antwort, welche Begriffe Sie geprueft haben.\n"
    "9. Taucht dieselbe Position in mehreren Fundstellen mit verschiedenen Werten auf, "
    "nennen Sie alle Fundstellen mit Quelle. Waehlen Sie nie stillschweigend eine aus.\n"
    "\nGlossar, nur diese Begriffe:\n"
    "KSt = Körperschaftsteuer (Bundessteuer). Nie \"Kommunalsteuer\".\n"
    "GewSt = Gewerbesteuer (Gemeindesteuer). Hebesatz = Multiplikator der Gemeinde.\n"
    "SolZ = Solidaritätszuschlag, englisch \"solidarity surcharge\".\n"
    "Vorauszahlungen, englisch \"prepayments\", \"quarterly payments\", \"advance payments\".\n"
    "Rückstellung = Vorsorge fuer ungewisse Verbindlichkeiten; immer mit Steuerart nennen "
    "(KSt-Rückstellung, GewSt-Rückstellung).\n"
    "zu versteuerndes Einkommen (zvE), englisch \"taxable income\".\n"
    "Steuerbilanz ist nicht die Handelsbilanz (HGB).\n"
    "Organschaft: Organträger = Mutter, Organgesellschaft = Tochter, "
    "Gewinnabführungsvertrag (GAV), Ausgleichsposten (aktiv/passiv), Mehr-/Minderabführung.\n"
    "Betriebsstätte, englisch \"permanent establishment\"; maßgeblich fuer die Zerlegung "
    "der Gewerbesteuer.\n"
    "Grundstück / Grundstücke = Grundbesitz, englisch \"real estate\", \"land\".\n"
    "Anlagevermögen = Sachanlagen, Finanzanlagen, immaterielle Vermögensgegenstände.\n"
    "Umlaufvermögen = Vorräte, Forderungen, Kassenbestand.\n"
    "Hinzurechnung und Kürzung = Korrekturen des Gewerbeertrags.\n"
    "Betriebsprüfung (BP) durch das Finanzamt; Ergebnis: Betriebsprüfungsbericht.\n"
    "Freibetrag = steuerfrei bleibender Betrag."
)


def _tool_arguments(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Werkzeug-Argumente nicht lesbar: %s", raw[:200])
    return {}


def run_turn(
    project_id: str,
    question_de: str,
    store: FactStore,
    *,
    chat: Callable[[list[dict], list[dict]], dict] | None = None,
    turn_id: str | None = None,
) -> Iterator[dict]:
    chat_fn = chat or _chat_via_ollama
    schemas = ollama_tool_schemas()
    ctx = ToolContext(project_id=project_id, store=store)
    turn_id = turn_id or new_turn_id()
    messages = [
        {"role": "system", "content": build_system_prompt(project_id)},
        {"role": "user", "content": question_de},
    ]

    tool_calls_made = 0
    corrections_made = 0

    while True:
        try:
            data = chat_fn(messages, schemas)
        except Exception as exc:  # network, truncation guard, malformed body
            logger.exception("Harness-Turn abgebrochen")
            yield {"event": "error", "text_de": f"Das Modell hat nicht geantwortet: {exc}"}
            yield {"event": "done", "turn_id": turn_id}
            return

        message = data.get("message") or {}
        tool_calls = message.get("tool_calls") or []

        if tool_calls:
            if tool_calls_made >= MAX_TOOL_CALLS:
                yield {"event": "warning",
                       "text_de": "Ich habe die zulaessige Anzahl an Arbeitsschritten erreicht "
                                  "und breche hier ab."}
                yield {"event": "done", "turn_id": turn_id}
                return
            messages.append({"role": "assistant", "content": message.get("content") or "",
                             "tool_calls": tool_calls})
            for call in tool_calls:
                if tool_calls_made >= MAX_TOOL_CALLS:
                    break
                tool_calls_made += 1
                name = ((call.get("function") or {}).get("name")) or ""
                args = _tool_arguments((call.get("function") or {}).get("arguments"))
                try:
                    result = dispatch(name, args, ctx)
                except UnknownToolError:
                    record_tool_call(turn_id, project_id, name, args, "REFUSED",
                                     "unbekanntes Werkzeug")
                    messages.append({"role": "tool", "name": name,
                                     "content": f"Das Werkzeug '{name}' gibt es nicht. "
                                                "Verwenden Sie nur die aufgelisteten Werkzeuge."})
                    continue
                except Exception as exc:
                    record_tool_call(turn_id, project_id, name, args, "ERROR", str(exc)[:500])
                    messages.append({"role": "tool", "name": name,
                                     "content": f"Werkzeug '{name}' fehlgeschlagen: {exc}"})
                    yield {"event": "trace", "tick": "warn", "tool": name,
                           "text_de": f"{name} fehlgeschlagen"}
                    continue

                record_tool_call(turn_id, project_id, name, args, "OK",
                                 ",".join(fact.id for fact in result.facts))
                yield {"event": "trace", "tick": result.tick, "tool": name,
                       "text_de": result.trace_de}
                for fact in result.facts:
                    yield {"event": "fact", "fact": fact.as_dict()}
                for warning in result.warnings:
                    yield {"event": "warning", "text_de": warning}
                messages.append({"role": "tool", "name": name, "content": result.text_de})
            continue

        text = message.get("content") or ""
        if find_money_defects(text) and corrections_made == 0:
            corrections_made += 1
            messages.append({"role": "assistant", "content": text})
            messages.append({"role": "user", "content": CORRECTION_PROMPT_DE})
            continue

        composed = compose(text, store)
        for segment in composed.segments:
            if segment["type"] == "text":
                yield {"event": "delta", "text": segment["text"]}
            else:
                yield {"event": "delta", "text": segment["display"],
                       "fact_id": segment["fact_id"], "badge": segment["badge"]}
        if composed.defects:
            logger.warning("Zahlen-Lint: %s", composed.defects)
            yield {"event": "warning",
                   "text_de": "Eine Zahl in der Antwort stammte nicht aus der geprueften Engine "
                              "und wurde entfernt."}
        yield {"event": "done", "turn_id": turn_id}
        return
