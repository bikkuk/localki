"""
formula_pipeline.py — Module 4 of LocalKI Excel Intelligence System

Extracts cell values and formula strings via double-load openpyxl,
attempts evaluation using the formulas library (pure Python),
explains formula logic in German via local Ollama LLM.

No Excel installation required. No xlwings. No Microsoft dependency.
No cloud. No internet. All user-facing messages in German.

Usage:
    python formula_pipeline.py datei.xlsx Bilanz D14
    python formula_pipeline.py datei.xlsx Bilanz D14:D20
"""

import logging
import re
import sys
import threading
from pathlib import Path
from typing import Any, Optional

import openpyxl
from .engine_config import get_num_ctx, get_ollama_model, get_ollama_url
from langchain_core.prompts import PromptTemplate
from langchain_community.llms import Ollama

from app.core.ollama_guard import langchain_llm

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("formula_pipeline")
_explanation_llms: dict[tuple[str, float, int], Ollama] = {}
_explanation_llms_lock = threading.Lock()


# ---------------------------------------------------------------------------
# LLM setup
# ---------------------------------------------------------------------------

def get_explanation_llm() -> Ollama:
    """Ollama for formula explanation — temperature 0.1 for slight flexibility."""
    # num_ctx is part of the key and sent explicitly: this was the one
    # LangChain site that left the window to the server (ollama_guard rule 1).
    key = (get_ollama_model(), 0.1, 512, get_num_ctx())
    llm = _explanation_llms.get(key)
    if llm is None:
        with _explanation_llms_lock:
            llm = _explanation_llms.get(key)
            if llm is None:
                llm = langchain_llm(
                    base_url=get_ollama_url(),
                    model=key[0],
                    temperature=key[1],
                    num_predict=key[2],
                    num_ctx=key[3],
                )
                _explanation_llms[key] = llm
    return llm


# ---------------------------------------------------------------------------
# Explanation prompt
# ---------------------------------------------------------------------------

EXPLANATION_PROMPT = PromptTemplate(
    input_variables=[
        "cell_ref", "sheet_name", "formula_string",
        "cached_value", "evaluated_value", "evaluation_note",
    ],
    template=(
        "Du bist ein Steuerberater-Assistent. Erklaere die folgende "
        "Excel-Formel auf Deutsch in 2-3 Saetzen. Keine technischen Details, "
        "nur was die Formel inhaltlich berechnet und wozu sie dient.\n\n"
        "Zelle: {cell_ref}\n"
        "Blatt: {sheet_name}\n"
        "Formel: {formula_string}\n"
        "Gecachter Wert: {cached_value}\n"
        "Berechneter Wert: {evaluated_value}\n"
        "{evaluation_note}\n\n"
        "Erklaerung auf Deutsch:"
    ),
)

NO_FORMULA_PROMPT = PromptTemplate(
    input_variables=["cell_ref", "sheet_name", "cached_value"],
    template=(
        "Du bist ein Steuerberater-Assistent. Die folgende Zelle enthaelt "
        "keine Formel, sondern einen direkten Wert. Beschreibe kurz auf Deutsch, "
        "was dieser Wert darstellen koennte, basierend auf dem Blatt- und Zellkontext.\n\n"
        "Zelle: {cell_ref}\n"
        "Blatt: {sheet_name}\n"
        "Wert: {cached_value}\n\n"
        "Beschreibung auf Deutsch:"
    ),
)


# ---------------------------------------------------------------------------
# Cross-reference detection
# ---------------------------------------------------------------------------

# Matches patterns like Sheet2!A1, 'Blatt Name'!B5, [external.xlsx]Sheet1!C3
CROSS_SHEET_PATTERN = re.compile(r"(?:'[^']+'\!|[A-Za-z0-9_äöüÄÖÜß]+\!)")
CROSS_FILE_PATTERN = re.compile(r"\[.+?\]")


def detect_references(formula: str) -> dict:
    """
    Detect cross-sheet and cross-file references in a formula string.
    Returns dict with 'cross_sheet' (list of sheet names) and 'cross_file' (bool).
    """
    result = {"cross_sheet": [], "cross_file": False}

    if not formula:
        return result

    # Cross-file references: [filename.xlsx]Sheet!Cell
    if CROSS_FILE_PATTERN.search(formula):
        result["cross_file"] = True

    # Cross-sheet references: SheetName!Cell or 'Sheet Name'!Cell
    sheet_refs = CROSS_SHEET_PATTERN.findall(formula)
    for ref in sheet_refs:
        # Clean up: remove ! and quotes
        sheet = ref.rstrip("!").strip("'")
        if sheet not in result["cross_sheet"]:
            result["cross_sheet"].append(sheet)

    return result


# ---------------------------------------------------------------------------
# Formula evaluation via formulas library
# ---------------------------------------------------------------------------

def try_evaluate_formula(
    formula_string: str,
    file_path: str,
    sheet_name: str,
    cell_ref: str,
) -> tuple[Any, str]:
    """
    Attempt to evaluate a formula using the formulas library.

    Returns:
        (evaluated_value, method_string)
        method_string is one of: 'formulas_lib', 'failed'
    """
    try:
        import formulas

        # Build the full cell address for formulas library
        # formulas expects format like: '[file.xlsx]SheetName'!CellRef
        xl_model = formulas.ExcelModel().loads(file_path).finish()
        result = xl_model.calculate()

        # Try to extract the specific cell value from results
        # formulas returns a dict keyed by sheet references
        target_key = None
        for key in result:
            key_str = str(key).upper()
            if sheet_name.upper() in key_str and cell_ref.upper() in key_str:
                target_key = key
                break

        if target_key is not None:
            val = result[target_key]
            # Handle numpy arrays / single values
            if hasattr(val, 'item'):
                val = val.item()
            elif hasattr(val, '__iter__') and not isinstance(val, str):
                try:
                    val = list(val)[0]
                except (IndexError, TypeError):
                    val = str(val)
            return val, "formulas_lib"
        else:
            logger.info(
                f"Formulas-Bibliothek: Zelle {cell_ref} nicht im Ergebnis gefunden — "
                f"nur gecachter Wert wird verwendet."
            )
            return None, "failed"

    except ImportError:
        logger.warning("Formulas-Bibliothek nicht installiert — Evaluation übersprungen.")
        return None, "failed"
    except Exception as e:
        logger.info(
            f"Formulas-Evaluation nicht möglich für {cell_ref}: {e} — "
            f"LLM-Erklärung basiert auf Formeltext und gecachtem Wert."
        )
        return None, "failed"


# ---------------------------------------------------------------------------
# Cell extraction via openpyxl double-load
# ---------------------------------------------------------------------------

def _load_workbooks(file_path: str) -> tuple:
    """
    Double-load the Excel file.
    Returns (wb_values, wb_formulas).
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Datei nicht gefunden: {file_path}")
    if path.suffix.lower() != ".xlsx":
        raise ValueError(
            f"Nicht unterstützter Dateityp: {path.suffix} — aktuell werden nur .xlsx-Dateien unterstützt."
        )

    wb_values = openpyxl.load_workbook(file_path, data_only=True)
    wb_formulas = openpyxl.load_workbook(file_path, data_only=False)

    return wb_values, wb_formulas


def _get_cell_data(
    wb_values: openpyxl.Workbook,
    wb_formulas: openpyxl.Workbook,
    sheet_name: str,
    cell_ref: str,
) -> tuple[Any, Optional[str]]:
    """
    Extract cached value and formula string for a cell.
    Returns (cached_value, formula_string_or_None).
    """
    # Validate sheet exists
    if sheet_name not in wb_values.sheetnames:
        available = ", ".join(wb_values.sheetnames)
        raise ValueError(
            f"Blatt '{sheet_name}' nicht gefunden. Verfügbare Blätter: {available}"
        )

    ws_values = wb_values[sheet_name]
    ws_formulas = wb_formulas[sheet_name]

    cached_value = ws_values[cell_ref].value
    formula_cell = ws_formulas[cell_ref].value

    # If the formula cell starts with '=', it's a formula
    formula_string = None
    if isinstance(formula_cell, str) and formula_cell.startswith("="):
        formula_string = formula_cell

    return cached_value, formula_string


# ---------------------------------------------------------------------------
# Main explain function
# ---------------------------------------------------------------------------

def explain_cell(
    file_path: str,
    sheet_name: str,
    cell_ref: str,
) -> dict:
    """
    Main entry point for single cell explanation.

    Args:
        file_path:  Path to Excel file.
        sheet_name: Name of the sheet.
        cell_ref:   Cell reference (e.g., 'D14', 'B7').

    Returns:
        dict with keys:
            - cell_ref: str
            - sheet_name: str
            - cached_value: any
            - formula_string: str or None
            - evaluated_value: any or None
            - evaluation_method: 'formulas_lib' | 'cached_only' | 'no_formula'
            - cross_file_reference: bool
            - explanation_german: str
            - warning: str or None
    """
    result = {
        "cell_ref": cell_ref.upper(),
        "sheet_name": sheet_name,
        "cached_value": None,
        "formula_string": None,
        "evaluated_value": None,
        "evaluation_method": "no_formula",
        "cross_file_reference": False,
        "explanation_german": "",
        "warning": None,
    }

    # Step 1: Double-load and extract cell data
    try:
        wb_values, wb_formulas = _load_workbooks(file_path)
    except (FileNotFoundError, ValueError) as e:
        result["warning"] = str(e)
        result["explanation_german"] = str(e)
        return result

    try:
        cached_value, formula_string = _get_cell_data(
            wb_values, wb_formulas, sheet_name, cell_ref
        )
    except ValueError as e:
        result["warning"] = str(e)
        result["explanation_german"] = str(e)
        wb_values.close()
        wb_formulas.close()
        return result

    result["cached_value"] = cached_value
    result["formula_string"] = formula_string

    # Handle None cached value
    if cached_value is None and formula_string is None:
        result["warning"] = "Zelle ist leer."
        result["explanation_german"] = (
            f"Die Zelle {cell_ref} im Blatt '{sheet_name}' ist leer — "
            f"sie enthält weder einen Wert noch eine Formel."
        )
        wb_values.close()
        wb_formulas.close()
        return result

    # Step 2: No formula — plain value
    if formula_string is None:
        result["evaluation_method"] = "no_formula"
        logger.info(f"Zelle {cell_ref}: kein Formel — direkter Wert: {cached_value}")

        try:
            llm = get_explanation_llm()
            prompt = NO_FORMULA_PROMPT.format(
                cell_ref=cell_ref,
                sheet_name=sheet_name,
                cached_value=str(cached_value),
            )
            explanation = llm.invoke(prompt).strip()
            result["explanation_german"] = (
                f"Diese Zelle enthält keine Formel — direkter Wert. {explanation}"
            )
        except Exception as e:
            logger.warning(f"LLM-Erklärung fehlgeschlagen: {e}")
            result["explanation_german"] = (
                f"Diese Zelle enthält keine Formel — direkter Wert: {cached_value}"
            )

        wb_values.close()
        wb_formulas.close()
        return result

    # Step 3: Formula present — check references
    refs = detect_references(formula_string)
    result["cross_file_reference"] = refs["cross_file"]

    if refs["cross_file"]:
        result["warning"] = (
            "Diese Formel verweist auf eine externe Datei. "
            "Der Verweis kann nicht aufgelöst werden, ohne die externe Datei zu laden."
        )
        logger.warning(f"Zelle {cell_ref}: Externe Dateireferenz erkannt in Formel: {formula_string}")

    # Step 4: Try formulas library evaluation (bonus path)
    evaluated_value = None
    eval_method = "cached_only"
    evaluation_note = ""

    if not refs["cross_file"]:
        evaluated_value, eval_status = try_evaluate_formula(
            formula_string, file_path, sheet_name, cell_ref
        )
        if eval_status == "formulas_lib" and evaluated_value is not None:
            eval_method = "formulas_lib"
            result["evaluated_value"] = evaluated_value

            # Check if evaluation matches cached value
            try:
                if cached_value is not None:
                    cached_num = float(str(cached_value))
                    eval_num = float(str(evaluated_value))
                    if abs(cached_num - eval_num) < 0.01:
                        evaluation_note = (
                            "Die Formelbibliothek bestätigt: der berechnete Wert "
                            "stimmt mit dem gecachten Wert überein."
                        )
                    else:
                        evaluation_note = (
                            f"Hinweis: Der berechnete Wert ({evaluated_value}) weicht "
                            f"vom gecachten Wert ({cached_value}) ab. Der gecachte Wert "
                            f"stammt aus der letzten Berechnung in Excel."
                        )
            except (ValueError, TypeError):
                evaluation_note = "Wertevergleich nicht möglich (unterschiedliche Datentypen)."

    result["evaluation_method"] = eval_method

    # Handle None cached value with formula present. result["warning"] may be
    # None here (initialized so) - concatenating None crashed the whole
    # explanation for formula cells without cached values (fixed in 2.4).
    if cached_value is None:
        result["warning"] = (
            (result.get("warning") or "") +
            " Kein gecachter Wert vorhanden. "
            "Datei wurde möglicherweise ohne Neuberechnung gespeichert."
        ).strip()

    # Step 5: LLM explanation
    try:
        llm = get_explanation_llm()
        prompt = EXPLANATION_PROMPT.format(
            cell_ref=cell_ref,
            sheet_name=sheet_name,
            formula_string=formula_string,
            cached_value=str(cached_value) if cached_value is not None else "Nicht verfügbar",
            evaluated_value=str(evaluated_value) if evaluated_value is not None else "Nicht berechnet",
            evaluation_note=evaluation_note,
        )
        explanation = llm.invoke(prompt).strip()
        result["explanation_german"] = explanation
    except Exception as e:
        logger.warning(f"LLM-Erklärung fehlgeschlagen: {e}")
        result["explanation_german"] = (
            f"Die Zelle {cell_ref} enthält die Formel: {formula_string}. "
            f"Gecachter Wert: {cached_value}."
        )

    # Add cross-file warning to explanation if needed
    if refs["cross_file"]:
        result["explanation_german"] += (
            f"\n\nHinweis: Diese Formel verweist auf eine externe Datei. "
            f"Die referenzierten Werte konnten nicht geladen werden."
        )

    # Cross-sheet info
    if refs["cross_sheet"]:
        sheets_str = ", ".join(refs["cross_sheet"])
        logger.info(f"Zelle {cell_ref}: Blattübergreifende Referenzen: {sheets_str}")

    wb_values.close()
    wb_formulas.close()

    logger.info(
        f"Zelle {cell_ref} erklärt: Methode={eval_method}, "
        f"Formel={'ja' if formula_string else 'nein'}, "
        f"Extern={refs['cross_file']}"
    )

    return result


# ---------------------------------------------------------------------------
# Range explanation
# ---------------------------------------------------------------------------

def explain_range(
    file_path: str,
    sheet_name: str,
    cell_range: str,
) -> list[dict]:
    """
    Explain a range of cells (e.g., 'D14:D20').

    Args:
        file_path:  Path to Excel file.
        sheet_name: Name of the sheet.
        cell_range: Cell range string (e.g., 'D14:D20').

    Returns:
        List of result dicts, one per cell.
    """
    # Parse range
    match = re.match(
        r"([A-Za-z]+)(\d+):([A-Za-z]+)(\d+)",
        cell_range.strip(),
    )
    if not match:
        return [{
            "cell_ref": cell_range,
            "sheet_name": sheet_name,
            "warning": f"Ungültiger Zellenbereich: {cell_range}",
            "explanation_german": f"Der Zellenbereich '{cell_range}' konnte nicht geparst werden.",
        }]

    col_start, row_start, col_end, row_end = match.groups()
    row_start, row_end = int(row_start), int(row_end)

    results = []

    # Simple case: same column, iterate rows
    if col_start.upper() == col_end.upper():
        for row in range(row_start, row_end + 1):
            cell_ref = f"{col_start.upper()}{row}"
            result = explain_cell(file_path, sheet_name, cell_ref)
            results.append(result)
    else:
        # Multi-column range: iterate columns then rows
        from openpyxl.utils import column_index_from_string, get_column_letter

        col_idx_start = column_index_from_string(col_start.upper())
        col_idx_end = column_index_from_string(col_end.upper())

        for row in range(row_start, row_end + 1):
            for col_idx in range(col_idx_start, col_idx_end + 1):
                col_letter = get_column_letter(col_idx)
                cell_ref = f"{col_letter}{row}"
                result = explain_cell(file_path, sheet_name, cell_ref)
                results.append(result)

    return results


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """
    CLI entry point.
    Usage:
        python formula_pipeline.py file.xlsx SheetName D14
        python formula_pipeline.py file.xlsx SheetName D14:D20
    """
    if len(sys.argv) < 4:
        print("Verwendung: python formula_pipeline.py <Datei> <Blattname> <Zelle oder Bereich>")
        print("Beispiel:   python formula_pipeline.py datei.xlsx Bilanz D14")
        print("Beispiel:   python formula_pipeline.py datei.xlsx Bilanz D14:D20")
        sys.exit(1)

    file_path = sys.argv[1]
    sheet_name = sys.argv[2]
    cell_ref = sys.argv[3]

    # Check if it's a range or single cell
    if ":" in cell_ref:
        print(f"Bereich: {cell_ref} in Blatt '{sheet_name}' von '{file_path}'")
        print("=" * 60)
        results = explain_range(file_path, sheet_name, cell_ref)
        for r in results:
            _print_result(r)
            print("-" * 60)
    else:
        print(f"Zelle: {cell_ref} in Blatt '{sheet_name}' von '{file_path}'")
        print("=" * 60)
        result = explain_cell(file_path, sheet_name, cell_ref)
        _print_result(result)


def _print_result(result: dict) -> None:
    """Pretty-print a single cell result."""
    print(f"Zelle:           {result.get('cell_ref', '?')}")
    print(f"Blatt:           {result.get('sheet_name', '?')}")
    print(f"Gecachter Wert:  {result.get('cached_value')}")
    print(f"Formel:          {result.get('formula_string') or 'Keine'}")
    print(f"Berechnet:       {result.get('evaluated_value') or 'N/A'}")
    print(f"Methode:         {result.get('evaluation_method', '?')}")
    print(f"Externe Datei:   {'Ja' if result.get('cross_file_reference') else 'Nein'}")
    if result.get("warning"):
        print(f"Warnung:         {result['warning']}")
    print(f"\nErklärung:\n{result.get('explanation_german', 'Keine Erklärung verfügbar.')}")


if __name__ == "__main__":
    main()
