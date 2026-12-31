"""Short German prose about how the user wants to be answered, safe to inject.

Two rules make this module boring in the way it needs to be:

⚠ **A preference may never carry a money figure, and this is checked twice**
(spec D8) — on write and again on injection. A stored preference reading
*"der offene Betrag beträgt 12.480 €"* would inject a stale figure into
**every** subsequent turn, upstream of the lint that exists to catch exactly
that, on a path nothing else would ever look at again. The second gate is not
redundancy: it also covers rows written before this rule existed, and rows
written by any future path that reaches the table directly.

**The caps refuse, they do not truncate** (D9). The learned block competes
with the tool schemas for ``num_ctx``; an unbounded memory degrades the
harness gradually and invisibly, which is the failure mode this project has
already lost a session to.
"""

from __future__ import annotations

import logging
import sqlite3

from app.core.config import settings
from app.harness.compose import find_money_defects
from app.learn import store

logger = logging.getLogger(__name__)

_HEADER_DE = "Was Sie aus frueheren Korrekturen wissen — beachten Sie das:"

# A rule that is one word is not a rule; a rule that is a paragraph is a
# prompt injection wearing a lab coat.
_MIN_CHARS = 8


def is_safe(text: str) -> bool:
    """A preference that would smuggle a figure into every future turn."""
    return not find_money_defects(text or "")


def record_from_correction(
    project_id: str,
    rule: str,
    applies_when: str = "",
    source_ref: str = "",
    priority: int = 1,
) -> int | None:
    """Offer a correction's extracted rule as a preference. Never raises.

    A correction must never be lost because the learning layer had an opinion
    about it — the caller is ``correction_store._extract_rule``, whose job is
    to save what the user wrote.
    """
    try:
        text = " ".join((rule or "").split())
        if len(text) < _MIN_CHARS:
            return None
        if len(text) > int(settings.learn_max_preference_chars):
            logger.info("Lernregel verworfen: zu lang (%d Zeichen)", len(text))
            return None
        if not is_safe(text):
            # First gate. See the module docstring for why there is a second.
            logger.warning("Lernregel verworfen: enthaelt eine Geldangabe")
            return None
        return store.insert_preference(
            project_id=project_id,
            text_de=text,
            applies_when=" ".join((applies_when or "").split()),
            source_ref=source_ref or "",
            priority=int(priority) if str(priority).lstrip("-").isdigit() else 1,
        )
    except sqlite3.OperationalError as exc:
        # Migration 5 has not run yet (a standalone script, or a test with a
        # throwaway app_home). A best-effort learning write must not shout a
        # traceback about a state the next backend start fixes by itself.
        if "no such table" in str(exc):
            logger.info("preferences: Lernspeicher noch nicht migriert — Regel verworfen")
            return None
        logger.exception("preferences: Regel konnte nicht gespeichert werden")
        return None
    except Exception:
        logger.exception("preferences: Regel konnte nicht gespeichert werden")
        return None


def active_texts(project_id: str) -> list[str]:
    """The preferences that survive the second money gate and the caps."""
    try:
        rows = store.read_preferences(project_id)
    except Exception:
        logger.exception("preferences: konnten nicht gelesen werden")
        return []

    max_items = max(0, int(settings.learn_max_preferences))
    max_chars = max(0, int(settings.learn_max_preference_chars))
    kept: list[str] = []
    used = 0
    for row in rows:
        if len(kept) >= max_items:
            break
        text = " ".join((row.get("text_de") or "").split())
        if not text:
            continue
        if not is_safe(text):
            # Second gate (D8) — this row went in before the rule existed, or
            # around it. It is dropped here rather than repaired: a preference
            # with its figure edited out is a sentence nobody wrote.
            logger.warning("Gespeicherte Lernregel uebersprungen: Geldangabe")
            continue
        if used + len(text) > max_chars:
            # Refuse the entry whole rather than cut it mid-sentence.
            break
        kept.append(text)
        used += len(text)
    return kept


def for_prompt(project_id: str) -> str:
    """The block appended to the harness system prompt, or ``""``."""
    if not (project_id or "").strip():
        return ""
    texts = active_texts(project_id)
    if not texts:
        return ""
    lines = "\n".join(f"- {text}" for text in texts)
    return f"{_HEADER_DE}\n{lines}"
