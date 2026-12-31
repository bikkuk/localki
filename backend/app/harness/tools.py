"""Tool handlers — thin adapters over calls that already exist and are tested.

Every handler returns a ToolResult: text for the model, one trace line for
The user, and any facts registered along the way. No handler computes a figure,
opens a shell, or writes outside the Mandant's own store.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from app.api.routes.spreadsheet import (
    QueryRequest,
    _workbook_dir,
    query_workbook,
    workbook_health,
)
from app.core.config import settings
from app.core.intake import IntakeOutcome, ingest_path
from app.core.services import get_knowledge_service
from app.harness import passages, references
from app.harness.contradictions import find_contradictions, format_contradictions
from app.harness.facts import Fact, FactSource, FactStore

logger = logging.getLogger(__name__)

# From config (harness_max_top_k), so a tier profile can raise it with num_ctx.
_MAX_SEARCH_TOP_K = settings.harness_max_top_k


@dataclass
class ToolContext:
    project_id: str
    store: FactStore


@dataclass
class ToolResult:
    text_de: str
    trace_de: str
    tick: str = "ok"  # "ok" | "warn"
    facts: list[Fact] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Set only by files.ingest: the intake caller needs the structured outcome
    # to decide where the file is moved, which a text blob cannot carry.
    outcome: IntakeOutcome | None = None


def list_workbooks(args: dict, ctx: ToolContext) -> ToolResult:
    """Read-only listing of what has been ingested for this Mandant."""
    workbook_dir = _workbook_dir(ctx.project_id)
    names = sorted(
        entry.name
        for entry in workbook_dir.iterdir()
        if entry.is_file() and entry.suffix.lower() in {".xlsx", ".xls"}
    ) if workbook_dir.exists() else []
    if not names:
        return ToolResult(
            text_de="Fuer diesen Mandanten ist noch keine Arbeitsmappe eingelesen.",
            trace_de="Keine Arbeitsmappe vorhanden",
            tick="warn",
        )
    listing = "\n".join(f"- {name}" for name in names)
    return ToolResult(
        text_de=f"Eingelesene Arbeitsmappen (workbook_id = Dateiname):\n{listing}",
        trace_de=f"{len(names)} Arbeitsmappe(n) gefunden",
    )


def health(args: dict, ctx: ToolContext) -> ToolResult:
    workbook_id = str(args.get("workbook_id") or "")
    response = workbook_health(ctx.project_id, workbook_id)
    lines = [
        f"- {sheet.sheet_name}: Aufnahme {sheet.ingest_status}, Formeln {sheet.formula_status}, "
        f"{sheet.row_count_ingested} Zeilen"
        for sheet in response.sheets
    ]
    complete = all(sheet.ingest_status == "COMPLETE" for sheet in response.sheets)
    text = f"Blattstatus von {workbook_id}:\n" + "\n".join(lines)
    if response.warnings:
        text += "\nWarnungen:\n" + "\n".join(f"- {w}" for w in response.warnings)
    return ToolResult(
        text_de=text,
        trace_de=(f"{workbook_id}: {len(response.sheets)} Blatt/Blaetter gelesen — "
                  + ("vollstaendig" if complete else "unvollstaendig")),
        tick="ok" if complete else "warn",
        warnings=list(response.warnings),
    )


def _known_workbooks(project_id: str) -> list[str]:
    workbook_dir = _workbook_dir(project_id)
    if not workbook_dir.exists():
        return []
    return sorted(
        entry.name for entry in workbook_dir.iterdir()
        if entry.is_file() and entry.suffix.lower() in {".xlsx", ".xls"}
    )


def _sheet_names(project_id: str, workbook_id: str) -> list[str]:
    try:
        return [sheet.sheet_name for sheet in workbook_health(project_id, workbook_id).sheets]
    except Exception:  # a health read must never turn a refusal into a crash
        logger.exception("Blattnamen nicht lesbar (%s)", workbook_id)
        return []


def _resolve_workbook(project_id: str, workbook_id: str) -> tuple[str, str, ToolResult | None]:
    """Turn whatever the model passed into a real workbook id, or refuse.

    the checklist has the user ask "... im Blatt <Name>?", so the model
    reaches for the SHEET name. That used to hit a filename-suffix check meant
    for uploads and came back as "nicht im unterstuetzten Format ... .xlsx/.xls"
    — a wrong diagnosis that sends her looking for a broken file.

    A sheet name held by exactly ONE workbook is not ambiguous, so it is
    resolved rather than bounced: the question already names the sheet, and the
    engine scopes to it. Held by several, it is a genuine question only the user can
    settle, and the tool refuses with every candidate named. Resolution is never
    silent — it goes in the trace line she reads.

    Returns ``(workbook_id, note_for_the_trace, refusal_or_None)``.
    """
    known = _known_workbooks(project_id)
    if not known or workbook_id in known:
        # The engine, not a directory listing, is the authority on what it can
        # answer. With nothing listed this hands the call straight through
        # rather than inventing a refusal from the filesystem — a listing that
        # disagreed with the engine would otherwise block a legitimate query.
        return workbook_id, "", None

    holders = [name for name in known if workbook_id in _sheet_names(project_id, name)]
    if len(holders) == 1:
        return holders[0], f"Blatt „{workbook_id}“ in {holders[0]}", None
    if holders:
        return workbook_id, "", ToolResult(
            text_de=(f"„{workbook_id}“ ist ein Blatt und kommt in mehreren "
                     f"Arbeitsmappen vor: {', '.join(holders)}. Bitte sagen Sie, "
                     "welche gemeint ist. Nennen Sie KEINE Zahl dazu."),
            trace_de=f"Blatt „{workbook_id}“ in {len(holders)} Arbeitsmappen",
            tick="warn",
        )
    return workbook_id, "", ToolResult(
        text_de=(f"„{workbook_id}“ ist keine eingelesene Arbeitsmappe. Vorhanden: "
                 f"{', '.join(known)}. Nennen Sie KEINE Zahl dazu."),
        trace_de=f"„{workbook_id}“ nicht gefunden",
        tick="warn",
    )


def query(args: dict, ctx: ToolContext) -> ToolResult:
    workbook_id = str(args.get("workbook_id") or "")
    question_de = str(args.get("question_de") or "")

    workbook_id, resolved_note, refusal = _resolve_workbook(ctx.project_id, workbook_id)
    if refusal is not None:
        return refusal

    response = query_workbook(
        ctx.project_id, QueryRequest(workbook_id=workbook_id, question_de=question_de)
    )

    if response.status == "REFUSED":
        return ToolResult(
            text_de=("Die Engine hat die Antwort verweigert: "
                     f"{response.answer_de} Nennen Sie KEINE Zahl dazu."),
            trace_de=(f"{workbook_id}: Antwort verweigert"
                      + (f" ({resolved_note})" if resolved_note else "")),
            tick="warn",
            warnings=list(response.warnings) or [response.answer_de],
        )

    if response.value is None or response.status != "VERIFIED":
        return ToolResult(
            text_de=(f"Engine-Antwort ohne gepruefte Zahl (Status {response.status}): "
                     f"{response.answer_de} Nennen Sie KEINE Zahl dazu."),
            trace_de=(f"{workbook_id}: Antwort ohne gepruefte Zahl ({response.status})"
                      + (f" ({resolved_note})" if resolved_note else "")),
            tick="warn",
            warnings=list(response.warnings),
        )

    # An aggregate may draw its rows from more than one sheet, and each
    # EvidenceItem already knows which. Keeping only the cell ref and labelling
    # the whole fact with ``selected_sheet`` cited "Summary_Mixed B4, K32, K144"
    # for a figure whose K32/K144 live in ESt_2024_messy and hold entirely
    # different numbers. The user opening K32 in Summary_Mixed finds nothing, which
    # is §6.14's wrong-sheet failure and an automatic FAIL in the checklist.
    # When the evidence spans sheets, every cell carries its own.
    evidence_sheets = {item.sheet for item in response.evidence if item.sheet}
    across_sheets = len(evidence_sheets) > 1
    cells = tuple(
        f"{item.sheet}!{item.cell_ref}" if across_sheets and item.sheet else item.cell_ref
        for item in response.evidence if item.cell_ref
    )
    sheet_label = (
        ", ".join(sorted(evidence_sheets)) if across_sheets
        else (response.selected_sheet or "")
    )
    fact = ctx.store.register(
        response.value,
        "VERIFIZIERT",
        FactSource(
            tool="spreadsheet.query",
            file=workbook_id,
            sheet=sheet_label,
            calc=f"{response.route_used or 'Abfrage'} ueber {len(cells)} Zelle(n)",
            cells=cells,
            sql=response.sql or "",
            route=response.route_used or "",
        ),
    )
    return ToolResult(
        text_de=(f"{fact.id} = {fact.display} · {workbook_id} · {fact.source.sheet} · "
                 f"{fact.source.calc} · VERIFIZIERT. "
                 f"Verwenden Sie im Text ausschliesslich ⟦{fact.id}⟧."),
        trace_de=(f"{workbook_id}: Wert ermittelt und geprueft"
                  + (f" ({resolved_note})" if resolved_note else "")),
        facts=[fact],
        warnings=list(response.warnings),
    )


def ingest(args: dict, ctx: ToolContext) -> ToolResult:
    """Not model-callable — invoked by an intake path when a file arrives.

    Kind-agnostic since 5.2: the same tool announces a workbook and a PDF,
    because ``ingest_path`` is what decides which they are.
    """
    raw_path = args.get("path")
    if not raw_path:
        raise ValueError("files.ingest benoetigt 'path'.")
    path = Path(str(raw_path))
    outcome = ingest_path(ctx.project_id, path, str(args.get("file_name") or path.name))
    return ToolResult(
        text_de=outcome.text_de,
        trace_de=outcome.trace_de,
        tick=outcome.tick,
        warnings=list(outcome.warnings),
        outcome=outcome,
    )


def _no_hits(service, project_id: str, query_text: str) -> ToolResult:
    """Say which of two very different things actually happened.

    "Retrieval returned nothing" and "the corpus does not contain this" are
    not the same claim, and only the second one is provable. The user acts on the
    difference: a false "you have no such document" ends a search that should
    have continued, while "I did not find it, but these files mention it"
    sends her to the right place. This project has already produced the bad
    version once, when a scan ingested as 30 characters and every question
    about it answered "nicht in den Dokumenten".
    """
    try:
        proof = service.corpus_mentions(project_id, query_text)
    except Exception:  # a missing proof must never break an honest refusal
        logger.exception("Bestandspruefung fehlgeschlagen (Mandant %s)", project_id)
        proof = None

    if proof is None or not proof.get("terms"):
        return ToolResult(
            text_de="Ich habe dazu keine passende Stelle gefunden.",
            trace_de="Dokumente durchsucht — kein Treffer",
            tick="warn",
        )

    if proof.get("corpus_empty"):
        return ToolResult(
            text_de="Fuer diesen Mandanten sind noch keine Dokumente eingelesen.",
            trace_de="Keine Dokumente vorhanden",
            tick="warn",
        )

    if proof["documents"]:
        listing = "\n".join(
            f"- {item['document_id']} (enthaelt: {', '.join(item['terms'])})"
            + (f"\n  „…{item['snippet']}…“" if item["snippet"] else "")
            for item in proof["documents"]
        )
        return ToolResult(
            text_de=(
                "Ich habe keine passende Stelle gefunden. Die Suchbegriffe kommen aber "
                "in diesen Dokumenten vor — bitte dort nachsehen:\n" + listing
            ),
            trace_de=f"Kein Treffer — Begriffe in {len(proof['documents'])} Dokument(en) vorhanden",
            tick="warn",
        )

    missing = ", ".join(f"„{term}“" for term in proof["missing"])
    return ToolResult(
        text_de=(
            f"Kein Dokument dieses Mandanten enthaelt {missing}. "
            "Das ist eine vollstaendige Pruefung ueber alle eingelesenen Texte, "
            "keine Schaetzung — nur ueber das, was eingelesen ist."
        ),
        trace_de=f"Kein Treffer — {len(proof['missing'])} Begriff(e) im Bestand nicht vorhanden",
        tick="warn",
    )


def documents_search(args: dict, ctx: ToolContext) -> ToolResult:
    query_text = str(args.get("query") or "")
    top_k = max(1, min(int(args.get("top_k") or 5), _MAX_SEARCH_TOP_K))
    service = get_knowledge_service()
    hits = service.search(ctx.project_id, query_text, top_k=top_k)
    if not hits:
        return _no_hits(service, ctx.project_id, query_text)
    formatted = "\n\n".join(
        _format_hit(index, hit, query_text) for index, hit in enumerate(hits)
    )
    text = ("Gefundene Stellen (nur zitieren, keine Zahlen daraus als gepruefte Werte "
            f"behandeln):\n\n{formatted}")

    # BUG-F05: rule 9 of the system prompt tells the model to name every
    # occurrence of a position that appears with different values. Until here
    # nothing on this path DETECTED one, so rule 9 fired on nothing and the
    # placeholder zero masked the real figure exactly as the user saw it.
    conflicts = find_contradictions(hits)
    conflict_block = format_contradictions(conflicts)
    if conflict_block:
        text = f"{conflict_block}\n\n{text}"

    block, unresolved, statutes = _follow_references(service, ctx.project_id, hits)
    text += block
    trace = f"{len(hits)} Stelle(n) in den Dokumenten gefunden"
    if conflicts:
        trace += f" — {len(conflicts)} Position(en) mit abweichenden Werten"
    if unresolved or statutes:
        trace += f" — {len(unresolved) + len(statutes)} Verweis(e) offen"
    return ToolResult(
        text_de=text,
        trace_de=trace,
        tick="warn" if (conflicts or unresolved or statutes) else "ok",
    )


def _format_hit(index: int, hit: dict, query_text: str = "") -> str:
    """Two granularities: the line to quote, then the region it came from.

    Handing over 1200 characters and hoping the model quotes the right
    sentence is how a correct chunk still produces a drifty claim.
    """
    header = (
        f"[{index + 1}] {hit['filename']}"
        + (f", Seite {hit['page_number']}" if hit.get("page_number", -1) > 0 else "")
    )
    body = hit["text"][:1200]
    lines = passages.best_lines(hit.get("text", ""), query_text) if query_text else []
    if not lines:
        return f"{header}:\n{body}"
    quoted = "\n".join(f"  „{line}“" for line in lines)
    return (
        f"{header}:\n"
        f"Belegstelle (hieraus zitieren):\n{quoted}\n"
        f"Zusammenhang:\n{body}"
    )


def _follow_references(service, project_id: str, hits: list[dict]):
    """Fetch what a passage points at, and refuse to invent what it cannot.

    A retrieved passage that says "siehe Anlage 2" is a redirection, not an
    answer; left alone the model fills the gap from priors. Internal pointers
    are fetched literally. Statute references are deliberately NOT fetched —
    the law is not in this corpus, and a model that half-remembers § 15 UStG
    is exactly the failure this is here to prevent.
    """
    seen_text = "\n".join(hit.get("text", "") for hit in hits)
    found = references.find_references(seen_text)
    if not found:
        return "", [], []

    statutes = [ref for ref in found if ref.kind == "statute"]
    internal = [ref for ref in found if ref.resolvable][: references.MAX_RESOLVED]

    # The citing passages themselves must not count as the resolution — that
    # would "resolve" a pointer to the text that made it.
    already_seen = {hit.get("text", "") for hit in hits}

    resolved: list[str] = []
    unresolved: list[str] = []
    for ref in internal:
        # Already satisfied: one of the retrieved passages IS the target.
        # Flagging it as missing would contradict the passages printed above it.
        if any(references.presents(hit.get("text", ""), ref.text) for hit in hits):
            continue
        try:
            matches = service.lookup_literal(
                project_id, ref.text, limit=1, exclude_texts=already_seen
            )
        except Exception:
            logger.exception("Verweis %s konnte nicht aufgeloest werden", ref.text)
            matches = []
        if matches:
            hit = matches[0]
            resolved.append(
                f"- {ref.text} → {hit['filename']}"
                + (f", Seite {hit['page_number']}" if hit.get("page_number", -1) > 0 else "")
                + f":\n  {hit['text'][:600]}"
            )
        else:
            unresolved.append(ref.text)

    block = ""
    if resolved:
        block += "\n\nAufgeloeste Verweise:\n" + "\n".join(resolved)
    if unresolved:
        block += (
            "\n\nDiese Verweise wurden in den Dokumenten NICHT gefunden: "
            + ", ".join(unresolved)
            + ". Sagen Sie das, statt den Inhalt zu vermuten."
        )
    if statutes:
        block += (
            "\n\nGesetzestext liegt hier nicht vor. Genannt, aber nicht nachgeschlagen: "
            + ", ".join(ref.text for ref in statutes)
            + ". Sie duerfen den Verweis nennen, aber nicht aus dem Gedaechtnis wiedergeben."
        )
    return block, unresolved, statutes


def derive(args: dict, ctx: ToolContext) -> ToolResult:
    op = str(args.get("op") or "")
    fact_ids = [str(fid) for fid in (args.get("fact_ids") or [])]
    fact = ctx.store.derive(op, fact_ids)
    return ToolResult(
        text_de=(f"{fact.id} = {fact.display} · berechnet · {fact.source.calc} · {fact.badge}. "
                 f"Verwenden Sie im Text ausschliesslich ⟦{fact.id}⟧."),
        trace_de=f"Wert berechnet ({op})",
        facts=[fact],
    )


def audio_minutes(args: dict, ctx: ToolContext) -> ToolResult:
    """What a recording SAID — quote plus timestamp, and no facts at all.

    ⚠ There is deliberately no ``ctx.store.register`` call in this function,
    and there must never be one (spec 5.4 D3). A spoken number has no glyph
    and no box: Whisper renders *zwoelftausendvierhundertachtzig* and
    *...achtundachtzig* as equally clean, equally confident digits. Because
    audio registers nothing, the money lint already redacts any figure the
    model copies out of a quote — the enforcement is the absence of code.
    """
    from app.audio import store as audio_store
    from app.audio.minutes import KIND_LABELS_DE

    document_id = str(args.get("document_id") or "")
    items = audio_store.read_items(ctx.project_id, document_id)
    info = audio_store.media_info(ctx.project_id, document_id)
    if not info:
        return ToolResult(
            text_de=f"Fuer „{document_id}“ liegt keine Aufnahme vor.",
            trace_de=f"{document_id}: keine Aufnahme",
            tick="warn",
        )
    if not items:
        return ToolResult(
            text_de=f"In der Aufnahme {document_id} wurden keine Beschluesse, Fristen "
                    "oder Aufgaben erkannt.",
            trace_de=f"{document_id}: keine Notizen",
            tick="warn",
        )

    wanted = str(args.get("kind") or "").strip().upper()
    if wanted:
        items = [item for item in items if item.kind == wanted]

    lines = [
        f"- [{item.timestamp_de}] {KIND_LABELS_DE.get(item.kind, item.kind)}"
        + (f" ({item.owner})" if item.owner else "")
        + f": „{item.quote}“"
        for item in items
    ]
    text = (
        f"Aus der Aufnahme {document_id} (gehoert, nicht geprueft — Zeitmarke zum "
        "Nachhoeren):\n" + "\n".join(lines) + "\n"
        "Zahlen aus einer Aufnahme sind KEINE gepruefte Groesse und duerfen nicht "
        "als Betrag genannt werden."
    )
    return ToolResult(
        text_de=text,
        trace_de=f"{document_id}: {len(items)} Notiz(en) aus der Aufnahme",
    )


def beleg_fields(args: dict, ctx: ToolContext) -> ToolResult:
    """Stored Beleg fields as ERKANNT facts — page, box and confidence each.

    Below the confidence floor NO fact is registered. A figure that cannot be
    trusted cannot be spoken, so the model has no placeholder to substitute
    and the money lint has nothing to let through (spec 5.3 §6).
    """
    from app.core.config import settings
    from app.ocr import fields as ocr_fields
    from app.ocr import store as ocr_store

    document_id = str(args.get("document_id") or "")
    rows = ocr_store.read_fields(ctx.project_id, document_id)
    if not rows:
        return ToolResult(
            text_de=f"Fuer „{document_id}“ liegen keine erkannten Belegdaten vor.",
            trace_de=f"{document_id}: keine Belegdaten",
            tick="warn",
        )

    floor = float(settings.ocr_min_confidence)
    facts: list[Fact] = []
    lines: list[str] = []
    refused: list[str] = []
    for row in rows:
        if row["confidence"] < floor:
            refused.append(f"{row['name']} (Seite {row['page_no']})")
            continue
        if row["value_num"] is None:
            lines.append(f"- {row['name']}: {row['value_text']}")
            continue
        fact = ctx.store.register(
            row["value_num"],
            "ERKANNT",
            FactSource(
                tool="documents.beleg_fields",
                file=document_id,
                sheet=f"Seite {row['page_no']}",
                page=int(row["page_no"]),
                bbox=tuple(float(value) for value in row["bbox"]),
                confidence=float(row["confidence"]),
            ),
            display=row["value_text"],
        )
        facts.append(fact)
        lines.append(f"- {row['name']}: ⟦{fact.id}⟧")

    warnings: list[str] = []
    if refused:
        warnings.append(
            "Diese Werte konnten nicht sicher gelesen werden und werden daher nicht "
            "genannt: " + ", ".join(refused) + "."
        )
    disagreement = ocr_fields.totals_disagree([
        ocr_fields.BelegField(
            row["name"], row["value_text"], row["value_num"], row["page_no"],
            tuple(row["bbox"]), row["confidence"], row["rule"],
        )
        for row in rows
    ])
    if disagreement:
        warnings.append(disagreement)

    text = f"Erkannte Belegdaten aus {document_id} (Badge ERKANNT, nicht geprueft):\n"
    text += "\n".join(lines) if lines else "(keine sicher lesbaren Werte)"
    if warnings:
        text += "\nHinweise:\n" + "\n".join(f"- {item}" for item in warnings)

    return ToolResult(
        text_de=text,
        trace_de=f"{document_id}: {len(facts)} Wert(e) erkannt"
                 + (f", {len(refused)} nicht sicher lesbar" if refused else ""),
        tick="warn" if (refused or disagreement) else "ok",
        facts=facts,
        warnings=warnings,
    )


def lookup_pattern(args: dict, ctx: ToolContext) -> ToolResult:
    """A proposal from the user's own confirmed history — and no facts at all.

    ⚠ There is deliberately no ``ctx.store.register`` call in this function,
    and there must never be one (spec 5.5 D4). A learned value is not a
    measured one: it is a count of what she has confirmed before, which is
    exactly the right basis for a *proposal* and exactly the wrong basis for
    a figure. Because nothing is registered, 5.1's money lint already redacts
    any number the model copies out of the proposal text -- the enforcement is
    the absence of code, as it is for audio.

    Retrieval is by exact normalised key. There is no similarity fallback,
    because on this app's own embedder a vendor's own "G.m.b.H." spelling
    scores 0.8922 and a direct competitor scores 0.8263 (spec 5.5 §2.1).
    """
    from app.learn import patterns

    scope = str(args.get("scope") or "buchung.konto").strip()
    key_raw = str(args.get("bezeichnung") or args.get("key") or "").strip()
    if not key_raw:
        return ToolResult(
            text_de="Ohne Bezeichnung (z. B. den Namen des Lieferanten) kann ich "
                    "nichts nachschlagen.",
            trace_de="Vorschlag: keine Bezeichnung angegeben",
            tick="warn",
        )

    result = patterns.lookup(ctx.project_id, scope, key_raw)
    if not result.is_proposal:
        return ToolResult(text_de=result.text_de,
                          trace_de=f"{key_raw}: kein Vorschlag", tick="warn")

    return ToolResult(
        text_de=result.text_de + "\nDies ist ein Vorschlag aus frueheren Faellen "
                                 "und keine geprüfte Groesse.",
        trace_de=f"{key_raw}: Vorschlag „{result.pattern.value}“ "
                 f"({result.pattern.n} bestaetigte Faelle)",
        tick="ok" if result.outcome == patterns.EINDEUTIG else "warn",
    )


def export_datev(args: dict, ctx: ToolContext) -> ToolResult:
    """Builds a Buchungsstapel — and never chooses a Konto to do it.

    ⚠ There is deliberately no branch in this function that fills a missing
    Konto, Gegenkonto or BU-Schluessel with a default (spec 5.7a D3). A Beleg
    whose Konto is unknown leaves in the report, not in the file. A default
    account is an invented account with a friendlier name, and unlike an
    invented figure it would arrive with a plausible number behind it.

    Nothing here registers a fact either: an exported row is not a measured
    quantity, so 5.1's money lint keeps redacting any figure the model copies
    out of the report text.
    """
    from pathlib import Path

    from app.core.config import settings
    from app.datev import export as datev_export
    from app.datev import profile as datev_profile
    from app.datev import validate as datev_validate
    from app.datev.export_inputs import collect_belege

    belegart = str(args.get("belegart") or "EINGANG").strip().upper()
    von = str(args.get("von") or "").strip()
    bis = str(args.get("bis") or "").strip()
    if not (von and bis):
        return ToolResult(
            text_de="Für welchen Zeitraum soll der Buchungsstapel erstellt werden? "
                    "Bitte Beginn und Ende angeben (JJJJMMTT).",
            trace_de="DATEV-Export: kein Zeitraum angegeben",
            tick="warn",
        )

    export_dir = Path(settings.app_home) / "Mandanten" / ctx.project_id / "Export"
    try:
        result = datev_export.run(ctx.project_id, belegart, von, bis,
                                  collect_belege(ctx.project_id, von, bis),
                                  export_dir)
    except (datev_profile.ProfileIncompleteError,
            datev_validate.ExportRefused, ValueError) as exc:
        return ToolResult(text_de=str(exc),
                          trace_de="DATEV-Export abgebrochen", tick="warn")

    return ToolResult(
        text_de=result.bericht_de + (
            "\nDer Stapel ist NICHT festgeschrieben: prüfen Sie ihn in DATEV "
            "wie gewohnt, bevor Sie ihn übernehmen."
            if result.zeilen else ""
        ),
        trace_de=f"DATEV-Export: {result.zeilen} Zeile(n), "
                 f"{result.ausgeschlossen} ausgeschlossen",
        tick="ok" if result.zeilen else "warn",
    )
