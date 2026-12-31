"""Recompute every stored key_norm after the normaliser has changed.

``patterns.lookup`` refuses outright while a Mandant's observations carry more
than one ``norm_version``, and this script is what that refusal names. The
refusal exists because aggregating across two versions splits one key in two:
"vierzig Mal" silently becomes "zweiundzwanzig und achtzehn", both fall under
the threshold, and a working feature turns itself off with no error anywhere.

``key_raw`` is never touched — it is what the user's own file said, and the whole
point of storing it is that a normaliser change stays recoverable.

Aufruf:

    .venv\\Scripts\\python scripts\\recompute_learned_keys.py            (Vorschau)
    .venv\\Scripts\\python scripts\\recompute_learned_keys.py --anwenden
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.central_db import connect  # noqa: E402
from app.learn.normalize import NORM_VERSION, normalize_key  # noqa: E402
from app.learn.store import db_path  # noqa: E402


def recompute(apply: bool) -> int:
    conn = connect(db_path())
    try:
        rows = conn.execute(
            "SELECT id, key_raw, key_norm, norm_version FROM learned_observations"
            " WHERE norm_version <> ?",
            (NORM_VERSION,),
        ).fetchall()
        if not rows:
            print(f"Nichts zu tun — alle Schluessel stehen auf Version {NORM_VERSION}.")
            return 0

        changed = [(row[0], normalize_key(row[1]), row[2]) for row in rows]
        moved = sum(1 for _, new, old in changed if new != old)
        print(f"{len(changed)} Beobachtung(en) auf Version {NORM_VERSION} zu heben, "
              f"davon {moved} mit geaendertem Schluessel.")
        for row_id, new, old in changed[:20]:
            marker = "->" if new != old else "=="
            print(f"  #{row_id}: '{old}' {marker} '{new}'")
        if len(changed) > 20:
            print(f"  ... und {len(changed) - 20} weitere.")

        if not apply:
            print("Vorschau - nichts geschrieben. Mit --anwenden ausfuehren.")
            return 0

        conn.execute("BEGIN IMMEDIATE")
        try:
            for row_id, new, _old in changed:
                conn.execute(
                    "UPDATE learned_observations SET key_norm = ?, norm_version = ?"
                    " WHERE id = ?",
                    (new, NORM_VERSION, row_id),
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        print(f"{len(changed)} Beobachtung(en) neu berechnet.")
        return 0
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Gespeicherte Lern-Schluessel auf die aktuelle Normalisierung heben.",
    )
    parser.add_argument("--anwenden", action="store_true",
                        help="Aenderungen schreiben (ohne dieses Flag nur Vorschau)")
    args = parser.parse_args()
    return recompute(apply=args.anwenden)


if __name__ == "__main__":
    raise SystemExit(main())
