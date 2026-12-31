"""The registry IS the authority surface: six tools, nothing else dispatchable.

Two rules live here rather than in a prompt:
  - Hidden, not refused. A disabled entry is absent from the model's tools AND
    from the empty state, so an unbuilt function cannot be advertised or
    apologised for. Deleting a tool deletes its advertisement.
  - Only the registry can be dispatched. An unknown name raises before
    anything executes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal

from app.harness import tools
from app.harness.tools import ToolContext, ToolResult


class UnknownToolError(KeyError):
    """Raised when the model names a tool that is not in the registry."""


@dataclass
class ToolSpec:
    name: str
    description_de: str
    parameters: dict
    handler: Callable[[dict, ToolContext], ToolResult]
    empty_state_de: str = ""
    enabled: bool = True
    model_callable: bool = True
    user_initiable: bool = True


REGISTRY: list[ToolSpec] = [
    ToolSpec(
        name="spreadsheet.list_workbooks",
        description_de="Listet die eingelesenen Arbeitsmappen dieses Mandanten. "
                       "Immer zuerst aufrufen, wenn die workbook_id unbekannt ist.",
        parameters={"type": "object", "properties": {}, "required": []},
        handler=tools.list_workbooks,
        user_initiable=False,
    ),
    ToolSpec(
        name="spreadsheet.health",
        description_de="Prueft je Blatt, ob die Arbeitsmappe vollstaendig eingelesen wurde "
                       "und ob Formeln erfasst sind.",
        parameters={
            "type": "object",
            "properties": {
                "workbook_id": {"type": "string", "description": "Dateiname der Arbeitsmappe"}
            },
            "required": ["workbook_id"],
        },
        handler=tools.health,
        user_initiable=False,
    ),
    ToolSpec(
        name="spreadsheet.query",
        description_de="Beantwortet eine Zahlenfrage aus einer Arbeitsmappe. Liefert einen "
                       "geprueften Wert mit Zellnachweis oder eine Verweigerung.",
        parameters={
            "type": "object",
            "properties": {
                "workbook_id": {"type": "string", "description": "Dateiname der Arbeitsmappe"},
                "question_de": {"type": "string", "description": "Die Frage auf Deutsch"},
            },
            "required": ["workbook_id", "question_de"],
        },
        handler=tools.query,
        empty_state_de="Fragen Sie nach einer Zahl aus einer Arbeitsmappe — ich antworte nur "
                       "mit geprüften Werten und zeige Ihnen die Zelle.",
    ),
    ToolSpec(
        name="files.ingest",
        description_de="Liest eine Datei vollstaendig ein — Arbeitsmappe oder Dokument.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "file_name": {"type": "string"},
            },
            "required": ["path"],
        },
        handler=tools.ingest,
        empty_state_de="Ziehen Sie eine Datei hierher oder legen Sie sie in den Mandanten-"
                       "Ordner — ich lese sie vollständig ein oder sage Ihnen, warum nicht.",
        model_callable=False,
    ),
    ToolSpec(
        name="documents.search",
        description_de="Durchsucht die Dokumente dieses Mandanten und liefert Textstellen "
                       "mit Quellenangabe. Keine geprueften Zahlen.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Suchbegriff oder Frage"},
                "top_k": {"type": "integer", "description": "Anzahl Stellen (1-8)"},
            },
            "required": ["query"],
        },
        handler=tools.documents_search,
        empty_state_de="Fragen Sie nach Inhalten aus Ihren Dokumenten — ich nenne die Quelle.",
    ),
    ToolSpec(
        name="documents.beleg_fields",
        description_de="Liefert die auf einem eingescannten Beleg erkannten Werte "
                       "(Rechnungsnummer, Datum, Netto, USt, Brutto). Diese Werte sind "
                       "ERKANNT, nicht geprueft — nennen Sie sie nie als gesichert.",
        parameters={
            "type": "object",
            "properties": {
                "document_id": {"type": "string", "description": "Dateiname des Belegs"}
            },
            "required": ["document_id"],
        },
        handler=tools.beleg_fields,
        empty_state_de="Legen Sie einen eingescannten Beleg ab — ich lese Betrag, Datum "
                       "und Steuer heraus und zeige Ihnen die Stelle im Bild.",
    ),
    ToolSpec(
        name="documents.audio_minutes",
        description_de="Liefert aus einer Tonaufnahme die erkannten Beschluesse, Fristen "
                       "und Aufgaben — jeweils woertliches Zitat und Zeitmarke. Das ist "
                       "GEHOERTES, nicht Geprueftes: nennen Sie daraus NIE einen Betrag "
                       "und NIE ein Datum als gesichert.",
        parameters={
            "type": "object",
            "properties": {
                "document_id": {"type": "string", "description": "Dateiname der Aufnahme"},
                "kind": {
                    "type": "string",
                    "enum": ["ENTSCHEIDUNG", "FRIST", "AUFGABE"],
                    "description": "Optional: nur eine Art",
                },
            },
            "required": ["document_id"],
        },
        handler=tools.audio_minutes,
        empty_state_de="Legen Sie eine Besprechungsaufnahme ab — ich halte Beschluesse, "
                       "Fristen und Aufgaben mit Zeitmarke fest.",
    ),
    ToolSpec(
        name="learn.lookup_pattern",
        description_de="Schlaegt anhand frueher BESTAETIGTER Faelle einen Wert vor "
                       "(z. B. das Konto zu einem Lieferanten) und nennt dazu, wie oft "
                       "und woher. Das ist ein VORSCHLAG, keine gepruefte Groesse: "
                       "uebernehmen Sie ihn nie ungefragt und nennen Sie ihn nie als "
                       "gesichert.",
        parameters={
            "type": "object",
            "properties": {
                "bezeichnung": {
                    "type": "string",
                    "description": "Name des Lieferanten oder Merkmal, z. B. "
                                   "„Telekom Deutschland GmbH“",
                },
                "scope": {
                    "type": "string",
                    "enum": ["buchung.konto", "buchung.gegenkonto",
                             "buchung.bu_schluessel", "ablage.mandant"],
                    "description": "Was nachgeschlagen werden soll (Standard: buchung.konto)",
                },
            },
            "required": ["bezeichnung"],
        },
        handler=tools.lookup_pattern,
        empty_state_de="Fragen Sie, wie ein Lieferant bisher gebucht wurde — ich nenne "
                       "den Wert nur, wenn ich ihn oft genug bestätigt gesehen habe.",
    ),
    ToolSpec(
        name="facts.derive",
        description_de="Rechnet mit bereits geprueften Werten (Differenz, Summe, prozentuale "
                       "Veraenderung). Rechnen Sie NIE selbst.",
        parameters={
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["diff", "sum", "pct_change"]},
                "fact_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": 'z. B. ["F1", "F2"]',
                },
            },
            "required": ["op", "fact_ids"],
        },
        handler=tools.derive,
        user_initiable=False,
    ),
    ToolSpec(
        name="datev.export_stapel",
        description_de="Erstellt aus erkannten Belegen einen DATEV-Buchungsstapel "
                       "(EXTF-Datei). Konto, Gegenkonto und BU-Schluessel stammen "
                       "AUSSCHLIESSLICH aus frueher bestaetigten Faellen — schlagen "
                       "Sie selbst niemals ein Konto oder einen BU-Schluessel vor. "
                       "Belege ohne bestaetigten Wert bleiben liegen und werden im "
                       "Bericht namentlich genannt.",
        parameters={
            "type": "object",
            "properties": {
                "belegart": {
                    "type": "string",
                    "enum": ["EINGANG", "AUSGANG"],
                    "description": "Eingangs- oder Ausgangsrechnungen. Ein Stapel "
                                   "enthaelt immer nur eine Belegart.",
                },
                "von": {"type": "string", "description": "Beginn des Zeitraums, JJJJMMTT"},
                "bis": {"type": "string", "description": "Ende des Zeitraums, JJJJMMTT"},
            },
            "required": ["von", "bis"],
        },
        handler=tools.export_datev,
        empty_state_de="Sobald Belege erkannt und Konten bestätigt sind, erstelle "
                       "ich daraus einen DATEV-Buchungsstapel.",
    ),
]

_HANDLERS: dict[str, ToolSpec] = {spec.name: spec for spec in REGISTRY}


def enabled_tools() -> list[ToolSpec]:
    return [spec for spec in REGISTRY if spec.enabled]


def model_tools() -> list[ToolSpec]:
    return [spec for spec in enabled_tools() if spec.model_callable]


def ollama_tool_schemas() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": spec.description_de,
                "parameters": spec.parameters,
            },
        }
        for spec in model_tools()
    ]


def empty_state_lines() -> list[str]:
    return [
        spec.empty_state_de
        for spec in enabled_tools()
        if spec.user_initiable and spec.empty_state_de
    ]


def dispatch(
    name: str,
    args: dict,
    ctx: ToolContext,
    *,
    caller: Literal["model", "user"] = "model",
) -> ToolResult:
    """Only the registry can be dispatched — and only by a caller entitled to it.

    A tool the model may not call is refused as ``UnknownToolError``, which is
    exactly what an absent tool raises: the model must not learn that a
    capability it is barred from exists. ``caller`` defaults to ``"model"`` so
    a future call site that forgets the argument fails closed.
    """
    spec = _HANDLERS.get(name)
    if spec is None or not spec.enabled:
        raise UnknownToolError(name)
    if caller == "model" and not spec.model_callable:
        raise UnknownToolError(name)
    return spec.handler(args or {}, ctx)
