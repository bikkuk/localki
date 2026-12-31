"""Import the user's own completed bookings so the learning layer can count them.

Ohne diesen Schritt hat die Lernschicht am ersten Tag nichts zu zaehlen: die
Schwelle (RAG_LEARN_MIN_OBSERVATIONS, Standard 3) sorgt dafuer, dass erst
mehrfach bestaetigte Zuordnungen ueberhaupt vorgeschlagen werden.

Dateiformat (Semikolon, UTF-8 — so exportieren DATEV und deutsches Excel):

    lieferant;konto;bu_schluessel;beleg_datum;beleg_nr
    Telekom Deutschland GmbH;6805;9;2026-03-14;RE-2026-0041

  lieferant      Pflicht. Schreibweise egal — GmbH/G.m.b.H./GROSS wird zusammengefasst.
  beleg_nr       Pflicht. Erkennt einen erneuten Import derselben Datei.
  beleg_datum    Pflicht. TT.MM.JJJJ oder JJJJ-MM-TT.
  konto          Optional, aber mindestens eine Wertspalte muss gefuellt sein.
  bu_schluessel  Optional.

Eine fehlerhafte Zeile bricht den GESAMTEN Stapel ab und nennt die Zeilennummer.
Nichts wird halb importiert: eine halbe Historie ist eine falsche Anzahl, und
eine falsche Anzahl ist ein falscher Vorschlag.

Aufruf:

    .venv\\Scripts\\python scripts\\import_booking_history.py ^
        --mandant muster-gmbh --datei buchungen.csv --stapel 2026-Q1
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.learn.history import HistoryImportError, import_csv  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Buchungshistorie eines Mandanten in die Lernschicht importieren.",
    )
    parser.add_argument("--mandant", required=True, help="project_id des Mandanten")
    parser.add_argument("--datei", required=True, type=Path, help="CSV-Datei (Semikolon)")
    parser.add_argument("--stapel", required=True,
                        help="Stapelkennung, z. B. 2026-Q1 — macht den Import wiederholbar")
    args = parser.parse_args()

    try:
        report = import_csv(args.mandant, args.datei, args.stapel)
    except HistoryImportError as exc:
        print(f"Abgebrochen: {exc}")
        return 2

    print(report.as_text_de())
    if report.already_present and not report.observations_written:
        print("Dieser Stapel war bereits importiert — es hat sich nichts geaendert.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
