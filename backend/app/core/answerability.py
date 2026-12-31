"""Does this workbook mention what the question is about — at all?

The absence proof for the numeric path, and the direct counterpart of
``KnowledgeService.corpus_mentions``, which has done the same job for the
document path since the beginning. The spreadsheet side never had one, and on
2026-08-04 a dry run showed what that costs:

    „Wie hoch war der Umsatz mit Kryptowaehrungen im Jahr 2019?"
        -> 91.265,52 EUR, badged VERIFIZIERT
    „Wie hoch ist der Bitcoin-Bestand?"
        -> 1.334,99 EUR from cells E52/E61 — the IDENTICAL answer the
           legitimate „Summe der Bruttobetraege im Blatt Belege_OCR" returns

Neither figure was invented. ``status = VERIFIED`` was granted because the
generated SQL RETURNED ROWS (``routes/spreadsheet.py``), and a question about
something absent falls through to a generic totals query that always returns
rows. The badge therefore certified arithmetic that was real and a subject that
was never there.

The field calls this answerability detection, and the current consensus (see
TrustSQL, arXiv 2403.15879; Boundary-Aware NL2SQL, arXiv 2601.10318) is to put
a DETERMINISTIC grounding check in front of the model rather than to trust a
confidence score — reasoning models are measurably poor at knowing what they
cannot answer (AbstentionBench, arXiv 2506.09038). That matches this project's
own standing rule: identity decisions are deterministic, never similarity,
because no threshold survived the 0.066 gap measured in 5.5.

Three deliberate choices, each the safe direction of its trade-off:

* **Substring, both ways.** German compounds cut in both directions: the label
  ``Brutto`` must ground the question word ``Bruttobetraege``, and the label
  ``Umsatzsteuerbescheid`` must ground ``Umsatzsteuer``. Over-reporting a
  mention only costs a wrong answer the OTHER guards still catch; falsely
  certifying an absence would refuse a question the user can legitimately ask.
* **Operations are not subjects.** ``Summe``, ``Durchschnitt``, ``Anzahl``
  describe what to compute, not what about. Requiring them to appear as labels
  would refuse almost every real question.
* **No terms means no proof.** A question carrying no content word at all
  ("Wie hoch ist das?") cannot be shown unanswerable, so it passes through and
  the existing guards decide. This function only ever speaks when it has
  positive evidence of absence.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

# Function words, plus the aggregation vocabulary. A question is ABOUT its
# nouns; "Summe" is the operation applied to them.
_STOPWORDS = frozenset("""
    der die das den dem des ein eine einer eines einem einen und oder aber
    ist sind war waren wird werden wurde wurden hat haben hatte hatten
    von vom zu zur zum mit auf fuer fur in im an am als auch nicht kein
    keine wie was wann wo wer welche welcher welches bei nach ueber uber
    the a an of to in for on and or is are was were be been how what when
    where which who bitte mir mich wir sie ich es sich dass da noch nur
    summe summen gesamt gesamtsumme durchschnitt mittelwert anzahl zahl
    hoch viel viele gross klein betrag betraege wert werte total totals
    sum average count amount value values much many high
    blatt blaetter tabelle arbeitsmappe datei spalte zeile zelle
    sheet table workbook file column row cell
    euro eur waehrung wahrung currency prozent
    jahr jahre jahres monat quartal periode year month quarter period
    gesellschaft unternehmen firma mandant mandanten betrieb konzern
    gmbh ag kg ohg ug company client
""".split())

_MIN_TERM_LEN = 3

# Which grammar is the question written in? Each word counts for the
# language whose questions actually use it: "die", "hat", "am", "es" for German
# (English questions about figures never say them), "will" and "not" for
# English. Words both languages use in such questions ("was", "also", "an",
# "in", "so") are in neither set and cannot tip the decision.
_EN_ONLY = frozenset("""
    the of and or is are were be been being how what when where which who whom
    whose why do does did done have has had having can could should would shall
    may might must will not this that these those there here its our their his
    her my your we they you he she it at by from with without into onto about
    over under between per than then no any all each every some me us them
""".split())
_DE_ONLY = frozenset("""
    der die das den dem des ein eine einer eines einem einen und oder aber ist
    sind war waren wird werden wurde wurden hat haben hatte hatten von vom zu
    zur zum mit auf fuer fur im am als auch nicht kein keine wie wann wo wer
    welche welcher welches bei nach ueber uber bitte mir mich wir sie ich es
    sich dass noch nur gibt gab
""".split())

# English is not capitalised by part of speech, so an English question has to
# be read word by word. These are the words that carry no subject: function
# words, the verbs a question about figures is built from, and qualifiers that
# never name a position. Anything else is a subject and must be a label.
_EN_FILLER = frozenset("""
    do does did done doing have has had having can could should would shall may
    might must will this that these those there here its our their his her my
    your we they you he she it me us them at by from with without into onto
    about over under between per than then not no any all each every some also
    just only please whole entire show shows list lists give gives tell tells
    find get gets got see look looks need needs want wants own owns owned hold
    holds held pay pays paid spend spends spent earn earns earned make makes
    made cost costs owe owes owed book books use uses used work works worked
    employ employs report reports net current previous last next first annual
    yearly monthly quarterly overall actual
""".split())

# Below this length a term grounds only on a whole label word (or a word it
# starts): "ust" must not ground on "August", nor "est" on "interest".
_MIN_SUBSTRING_LEN = 5
# A label word grounds a LONGER question word only from this length, and
# never when it is a function word: the label "Summe der Bruttobetraege" must
# not ground "Kinder" through "der", nor a sheet "ESt_2024" ground "Bestand".
_MIN_REVERSE_LEN = 4

# The columns that carry what a workbook is ABOUT. Deliberately not
# ``value_text``: a question word that happens to equal a stored VALUE is not
# evidence that the sheet is about that subject.
_LABEL_COLUMNS = (
    "label_text", "canonical_label", "label_normalized", "header_text",
    "section_title", "sheet_name", "period_text", "year_hint", "total_kind",
)

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_SPLIT = re.compile(r"[^0-9A-Za-zÄÖÜäöüß§]+")


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold().translate(_UMLAUTS)


def _singular(word: str) -> str:
    """One English plural ending off, for the filler check only."""
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _language(words: list[str]) -> str:
    """"de", "en", or "terse" (no grammar words at all, e.g. "Bitcoin holdings?")."""
    folded = [_fold(word) for word in words]
    english = sum(word in _EN_ONLY for word in folded)
    german = sum(word in _DE_ONLY for word in folded)
    if english > german:
        return "en"
    if german or english:
        return "de"     # German grammar, or a tie: keep the measured German rule
    return "terse"


def content_terms(question: str,
                  known_term: "Callable[[str], bool] | None" = None) -> list[str]:
    """The subjects a workbook would have to mention for this question to apply.

    **German** capitalises its nouns, and a question is about its nouns — so the
    orthography hands us the subject set for free, deterministically, with no
    model and no part-of-speech tagger. ``besitzt`` and ``hat`` are not
    subjects and must never have to appear as labels; ``Kryptowaehrungen`` and
    ``Neuseeland`` are, and their absence is exactly the evidence this needs.
    The first word is skipped: it is capitalised because the sentence starts
    there ("Besitzt die Gesellschaft ...?"), which says nothing about it being
    a noun. A lowercase word counts too when ``known_term`` recognises it as a
    domain term (the F03 synonym map), so "Wie hoch sind die prepayments?" is
    about prepayments.

    **English** has no such signal — the rule above returned ``[]`` for every
    English question, so the guard was silently off for the client's
    non-German companies. An English question is read word by word instead:
    every word that is not filler (function words, the verbs questions about
    figures are built from, qualifiers like "net" or "annual", participles) is
    a subject. A **terse** question with no grammar words at all ("Bitcoin
    holdings?") is read the same way, first word included.

    The trade-off is the documented one: an English question whose subject is
    implied rather than named may be refused with a precise reason. A refusal
    costs a rephrase; a false VERIFIZIERT costs the product.
    """
    words = [word for word in _SPLIT.split(question or "") if word]
    language = _language(words)
    if language == "de":
        candidates = [
            word for index, word in enumerate(words)
            if (index > 0 and word[:1].isupper() and not word.isupper())
            or (word[:1].islower() and known_term is not None and known_term(word))
        ]
    else:
        candidates = []
        for word in words:
            folded = _fold(word)
            if folded in _EN_FILLER or _singular(folded) in _EN_FILLER:
                continue
            if _singular(folded) in _STOPWORDS:
                continue
            if len(folded) >= 5 and folded.endswith("ed"):
                continue        # participles: reported, booked, accrued
            if len(folded) >= 6 and folded.endswith("ing") and not folded.endswith("ings"):
                continue        # gerunds / participles; "holdings" stays
            candidates.append(word)
    terms = [
        folded for folded in (_fold(word) for word in candidates)
        if len(folded) >= _MIN_TERM_LEN and folded not in _STOPWORDS
        and not folded.isdigit()
    ]
    return list(dict.fromkeys(terms))


@dataclass(frozen=True)
class Answerability:
    terms: tuple[str, ...]
    missing: tuple[str, ...]
    labels_empty: bool

    @property
    def provable_absence(self) -> bool:
        """True only with positive evidence that the subject is not present."""
        return bool(self.terms) and bool(self.missing) and not self.labels_empty


def _label_surface(db_path: str, file_name: str) -> str:
    columns = ", ".join(f"COALESCE({name}, '')" for name in _LABEL_COLUMNS)
    try:
        with sqlite3.connect(db_path) as connection:
            rows = connection.execute(
                f"SELECT DISTINCT {columns} FROM workbook_canonical_facts "
                "WHERE file_name = ? OR file_path = ?",
                (file_name, file_name),
            ).fetchall()
    except sqlite3.Error:
        # No table, no workbook, unreadable DB: all mean "cannot prove absence".
        return ""
    return _fold("  ".join(" ".join(str(cell) for cell in row) for row in rows))


def check(db_path: str, file_name: str, question: str,
          synonym_fn: "Callable[[str], list[str]] | None" = None,
          known_term_fn: "Callable[[str], bool] | None" = None) -> Answerability:
    """Which of the question's subjects appear nowhere in this workbook.

    ``synonym_fn`` maps ONE term to its own alternative spellings (BUG-F03):
    an SAP export labels its column ``prepayments`` inside an otherwise German
    workbook, so ``Vorauszahlungen`` must ground against the English word or
    this guard would refuse the exact question F03 was built to answer.

    It is deliberately per-term and not a shared pool. A pool lets a synonym of
    one word vouch for a completely different word — with the whole expanded
    query as the pool this check went vacuous, because ``ist`` grounds against
    almost any label and nothing was ever reported missing. ``Umsatz`` having a
    known translation must never certify ``Kryptowaehrungen``.
    """
    terms = content_terms(question, known_term=known_term_fn)
    surface = _label_surface(db_path, file_name)
    if not surface:
        return Answerability(tuple(terms), (), True)

    words = {word for word in _SPLIT.split(surface) if word}

    missing: list[str] = []
    for term in terms:
        if _grounded(term, surface, words):
            continue
        alternatives = [_fold(alt) for alt in (synonym_fn(term) if synonym_fn else [])]
        if any(alt != term and _grounded(alt, surface, words) for alt in alternatives):
            continue
        missing.append(term)
    return Answerability(tuple(terms), tuple(missing), False)


def _grounded(term: str, surface: str, words: set[str]) -> bool:
    """Both directions: the term inside a label, or a label inside the term.

    Substring both ways is what German compounds need ("Brutto" grounds
    "Bruttobetraege"; "Umsatzsteuerbescheid" grounds "Umsatzsteuer"). Short
    strings are where substring stops being evidence, so a short term must
    match a label word from its start, and a label word must be a real word
    of some length to vouch for a longer term.
    """
    if len(term) >= _MIN_SUBSTRING_LEN:
        if term in surface:
            return True
    elif any(word.startswith(term) for word in words):
        return True
    return any(
        len(word) >= _MIN_REVERSE_LEN and word not in _STOPWORDS
        and not word.isdigit() and word in term
        for word in words
    )


def refusal_de(result: Answerability, file_name: str) -> str:
    """The German reason, naming exactly what could not be found."""
    fehlend = ", ".join(f"„{term}“" for term in result.missing)
    return (
        f"Die Arbeitsmappe {file_name} enthält keine Position zu {fehlend}. "
        "Es wurde deshalb kein Wert berechnet — eine Summe über nicht "
        "vorhandene Positionen wäre keine Antwort auf Ihre Frage. "
        "Bitte prüfen Sie die Bezeichnung oder die Arbeitsmappe."
    )
