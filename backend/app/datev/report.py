"""What was left out, and why — in her language, assembled, never generated.

Without this the export silently drops invoices, which is the same failure
class as 5.2's folder watcher discarding every .xlsx: not exported, not
refused, not logged, and discovered months later when a figure does not add up.

Every sentence here is built from the exclusion reasons by string concatenation.
No model writes any part of it — the reasons already come from
``learn.patterns``, which states a count and a competing value rather than a
score (5.5 D6).
"""

from __future__ import annotations

from app.datev.proposal import Vorschlagsergebnis


def build(ergebnis: Vorschlagsergebnis, file_name: str | None) -> str:
    zeilen = len(ergebnis.buchungen)
    raus = len(ergebnis.ausschluesse)

    if zeilen == 0:
        kopf = ("Es konnte keine einzige vollständige Buchung gebildet werden — "
                "es wurde keine Datei erzeugt.")
    else:
        wort = "Buchung" if zeilen == 1 else "Buchungen"
        kopf = f"{zeilen} {wort} nach {file_name} exportiert."

    zeilen_de = [kopf]

    if raus == 0:
        zeilen_de.append("Es wurde nichts ausgelassen.")
    else:
        wort = "Beleg" if raus == 1 else "Belege"
        zeilen_de.append(f"{raus} {wort} wurden NICHT exportiert:")
        for ausschluss in ergebnis.ausschluesse:
            name = ausschluss.lieferant.strip() or "ohne erkannten Lieferanten"
            zeilen_de.append(
                f"  • {ausschluss.document_id} ({name}): {ausschluss.grund_de}")
        zeilen_de.append(
            "Diese Belege bleiben unverändert liegen. Sobald der fehlende Wert "
            "einmal bestätigt ist, lassen sie sich erneut exportieren."
        )

    # Anything that was changed rather than refused is named here. Nothing
    # silently differs between what she filed and what DATEV receives.
    if ergebnis.hinweise:
        zeilen_de.append("Hinweise:")
        zeilen_de.extend(f"  • {hinweis}" for hinweis in ergebnis.hinweise)

    return "\n".join(zeilen_de)
