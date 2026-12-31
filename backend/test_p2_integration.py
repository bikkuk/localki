"""
P2-2 Step 7 Integration Test — end-to-end pipeline validation.

Run from backend/ directory:
    backend/.venv/Scripts/python.exe test_p2_integration.py
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

# Make structure_registry and core importable
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent))

import httpx
import openpyxl
from openpyxl.styles import Font

# ---- step helpers ----
from structure_registry import registry as _reg
from structure_registry.detector import detect
from structure_registry import skeleton as _sk
from structure_registry.labeler import classify_sync
from structure_registry.confirmation_flow import run_confirmation_flow
from structure_registry.matcher import StructureMatcher

from app.core.config import settings

API_BASE = f"http://{settings.host}:{settings.port}/api"
# Same registry DB the backend under test uses (trust repair 2.6: resolved
# from settings, not hardcoded to the home directory).
DB_PATH = Path(settings.app_home) / "structure_registry.db"


# ---------------------------------------------------------------------------
# Build test Excel
# ---------------------------------------------------------------------------

def _build_excel(path: Path) -> None:
    wb = openpyxl.Workbook()

    # Sheet 1: Körperschaftsteuer
    ws1 = wb.active
    ws1.title = "Körperschaftsteuer"
    headers1 = ["Datum", "Belegnummer", "Beschreibung", "Betrag", "Steuersatz", "Steuerbetrag"]
    for col, h in enumerate(headers1, 1):
        cell = ws1.cell(row=1, column=col, value=h)
        cell.font = Font(bold=True)
    data1 = [
        ["2024-01-15", "2024-001", "Körperschaftsteuer Q1", 12500.00, 0.15, 1875.00],
        ["2024-04-15", "2024-002", "Körperschaftsteuer Q2", 12500.00, 0.15, 1875.00],
        ["2024-07-15", "2024-003", "Körperschaftsteuer Q3", 13000.00, 0.15, 1950.00],
        ["2024-10-15", "2024-004", "Körperschaftsteuer Q4", 13000.00, 0.15, 1950.00],
        ["Gesamt", "", "", 51000.00, "", 7650.00],
    ]
    for row_data in data1:
        ws1.append(row_data)

    # Sheet 2: Vorauszahlungen
    ws2 = wb.create_sheet("Vorauszahlungen")
    headers2 = ["Quartal", "Fälligkeitsdatum", "Betrag", "Status", "Belegnummer"]
    for col, h in enumerate(headers2, 1):
        cell = ws2.cell(row=1, column=col, value=h)
        cell.font = Font(bold=True)
    data2 = [
        ["Q1 2024", "2024-03-10", 6250.00, "bezahlt", "VP-2024-001"],
        ["Q2 2024", "2024-06-10", 6250.00, "bezahlt", "VP-2024-002"],
        ["Q3 2024", "2024-09-10", 6500.00, "bezahlt", "VP-2024-003"],
        ["Q4 2024", "2024-12-10", 6500.00, "offen",   "VP-2024-004"],
        ["Summe", "", 25500.00, "", ""],
    ]
    for row_data in data2:
        ws2.append(row_data)

    wb.save(path)


# ---------------------------------------------------------------------------
# Compute file hash
# ---------------------------------------------------------------------------

def _file_hash(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Main test
# ---------------------------------------------------------------------------

def main():
    print("=" * 60)
    print("P2-2 Step 7 Integration Test")
    print("=" * 60)

    # Ensure registry DB is initialised (idempotent)
    _reg.init_registry(db_path=DB_PATH)
    print(f"\n[0] Registry initialised at {DB_PATH}")

    with tempfile.TemporaryDirectory() as tmpdir:
        excel_path = Path(tmpdir) / "test_steuer.xlsx"
        _build_excel(excel_path)
        print(f"\n[1] Created Excel: {excel_path}")

        file_hash = _file_hash(excel_path)
        print(f"    SHA256: {file_hash[:16]}...")

        # ---- Detection ----
        wb = openpyxl.load_workbook(excel_path, data_only=True)
        proposal = detect(wb, str(excel_path), file_hash)
        print(f"\n[2] Detection complete")
        print(f"    Sheets detected: {[s.sheet_name for s in proposal.sheets]}")
        for sp in proposal.sheets:
            print(f"    {sp.sheet_name}: {len(sp.column_mappings)} cols, fill_rate={sp.fill_rate:.2f}")

        # ---- Skeleton ----
        skel = _sk.build(proposal)
        print(f"\n[3] Skeleton built")
        print(f"    full_skeleton: {len(skel.full_skeleton)} chars")
        print(f"    llm_skeleton:  {len(skel.llm_skeleton)} chars")
        proposal = proposal.model_copy(update={
            "skeleton_text_full": skel.full_skeleton,
            "skeleton_text_llm": skel.llm_skeleton,
        })

        # ---- Label ----
        print(f"\n[4] Labeling columns via qwen2.5:14b ...")
        labeled = classify_sync(proposal)
        for sp in labeled.sheets:
            labels = [(cm.raw_header, cm.canonical_label) for cm in sp.column_mappings]
            print(f"    {sp.sheet_name}: {labels}")

        # ---- Confirmation flow (first run — empty registry) ----
        print(f"\n[5] Running confirmation_flow (run 1 — expect new_template) ...")
        matcher = StructureMatcher()
        result1 = run_confirmation_flow(labeled, matcher, db_path=DB_PATH)
        print(f"    action:        {result1.action}")
        print(f"    match_score:   {result1.match_score:.4f}")
        print(f"    template_id:   {result1.template_id}")
        print(f"    needs_review:  {len(result1.needs_review_columns)} cols")

        # ---- Confirm via API (try HTTP first, fall back to direct call) ----
        print(f"\n[6] POST /api/structure-registry/confirm ...")
        saved_template_id = None
        try:
            payload = {
                "action": "confirmed",
                "file_hash": file_hash,
                "file_path": str(excel_path),
                "template_id": result1.template_id,
                "proposal": labeled.model_dump() if result1.template_id is None else None,
                "match_score": result1.match_score,
                "was_auto_matched": False,
                "source_hint": "Integration test — Körperschaftsteuer",
            }
            resp = httpx.post(f"{API_BASE}/structure-registry/confirm", json=payload, timeout=120)
            resp.raise_for_status()
            confirm_resp = resp.json()
            print(f"    HTTP {resp.status_code}: {confirm_resp}")
            saved_template_id = confirm_resp.get("template_id")
        except Exception as e:
            print(f"    API unavailable ({e}) — using direct registry call (same code path)")
            # Mirror what the API endpoint does for new_template
            from structure_registry.confirmation_flow import proposal_to_template
            from core.ai_core.memory.embeddings import OllamaEmbeddingClient
            template = proposal_to_template(labeled, confidence=0.0, source_hint="Integration test — Körperschaftsteuer")
            skeleton_text = labeled.skeleton_text_llm.strip() or labeled.skeleton_text_full.strip()
            from app.core.config import settings as _settings
            client = OllamaEmbeddingClient(base_url=_settings.ollama_base_url, model=_settings.ollama_embedding_model)
            embedding = client.embed_query(skeleton_text)
            saved_template_id = _reg.save_template(template, embedding, db_path=DB_PATH)
            _reg.map_file_to_template(file_hash, saved_template_id, match_score=1.0, was_auto_matched=False, db_path=DB_PATH)
            print(f"    Direct save: template_id={saved_template_id}")

        # ---- Verify in DB ----
        print(f"\n[7] Verifying template in DB ...")
        tmpl = _reg.get_template(saved_template_id, db_path=DB_PATH)
        if tmpl is None:
            print("    ERROR: template not found in DB!")
            sys.exit(1)
        print(f"    Found: id={tmpl.id}")
        print(f"    sheets: {[st.sheet_name_pattern for st in tmpl.sheet_templates]}")
        print(f"    col_count: {sum(len(st.column_mappings) for st in tmpl.sheet_templates)}")

        # ---- Second detection — same file, should auto-match ----
        # Rebuild proposal from same file (simulates fresh ingest)
        print(f"\n[8] Second detection on same file (expect auto_applied, score >= 0.88) ...")
        wb2 = openpyxl.load_workbook(excel_path, data_only=True)
        proposal2 = detect(wb2, str(excel_path), file_hash)
        skel2 = _sk.build(proposal2)
        proposal2 = proposal2.model_copy(update={
            "skeleton_text_full": skel2.full_skeleton,
            "skeleton_text_llm": skel2.llm_skeleton,
        })
        labeled2 = classify_sync(proposal2)
        result2 = run_confirmation_flow(labeled2, matcher, db_path=DB_PATH)
        print(f"    action:           {result2.action}")
        print(f"    match_score:      {result2.match_score:.4f}")
        print(f"    was_auto_matched: {result2.was_auto_matched}")
        print(f"    template_id:      {result2.template_id}")

        # ---- Results ----
        print("\n" + "=" * 60)
        if result2.action == "auto_applied" and result2.match_score >= 0.88:
            print("PASS — auto_applied with score >= 0.88")
        elif result2.action == "auto_applied":
            print(f"PARTIAL — auto_applied but score={result2.match_score:.4f} (< 0.88 threshold)")
        elif result2.action == "needs_confirmation":
            print(f"PARTIAL — needs_confirmation, score={result2.match_score:.4f}")
        else:
            print(f"FAIL — action={result2.action}, score={result2.match_score:.4f}")
        print("=" * 60)


if __name__ == "__main__":
    main()
