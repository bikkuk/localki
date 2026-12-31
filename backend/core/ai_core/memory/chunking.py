"""
Semantic chunker — splits text respecting document structure.
Priority order: paragraphs -> sentences -> characters (last resort only).
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.core.config import settings

if TYPE_CHECKING:
    from core.ai_core.memory.docling_ingestor import SectionNode, TableBlock

# Protect common German abbreviations from false sentence boundaries.
_ABBREV_RE = re.compile(
    r'\b(?:Abs|Art|Bzw|bzw|Ca|ca|etc|Fa|ggf|Hrsg|inkl|'
    r'Nr|No|sog|usw|vgl|zzgl|Dr|Ing|Jr|Prof|Sr|Str|str|Tel|Mio|Mrd|Lit)\.'
    r'|[a-zäöü]\.[A-ZÄÖÜ]\.',   # z.B., u.a., o.ä., i.V. …
    re.UNICODE,
)

# Sentence boundary: terminal punctuation, whitespace, then an uppercase start.
_SENT_SPLIT_RE = re.compile(
    r'(?<=[.!?])\s+(?=[A-ZÄÖÜ\u201C\u00AB\(\[])',
    re.UNICODE,
)


# Table separator row: |---|---|--- or |:--|:--:| etc.
_TABLE_SEP_RE = re.compile(r'^\s*\|[-:\s|]+\|\s*$')

# BUG-F01/F06: a line that carries a caption and ends in a figure — a balance
# sheet row, a Hebesatz row, an SAP account line. Most tables in this corpus
# arrive from PDF extraction WITHOUT pipes, so _is_table never saw them and
# they were cut at a character offset like prose. Measured before the fix, a
# 60-row provision block produced a chunk beginning 'Position 36 37.000,00
# EUR' — a figure whose category had stayed behind in the previous chunk.
_RECORD_LINE_RE = re.compile(
    r'^\s*\S.*[^\W\d_].*?\s+\d[\d.,]*\s*(?:EUR|€|TEUR|T€|%)?\s*$',
    re.UNICODE,
)

# Below this a block is short enough to survive whole anyway, and the check
# would start reading two-line prose as a table.
_MIN_RECORD_LINES = 4
_RECORD_LINE_SHARE = 0.6

# A caption is the heading directly above the rows. Two lines covers the
# common shape "Zerlegung der Gewerbesteuer" + the column-header row.
_MAX_CAPTION_LINES = 2


def prefix_chunk(chunk: str, prefix: str) -> str:
    """Prepend a context prefix to a chunk text for embedding.
    The un-prefixed chunk is stored as the ChromaDB document; the prefixed version
    is what gets embedded so the vector captures document/section context.
    """
    if not prefix:
        return chunk
    return prefix + " " + chunk


@dataclass
class StructuredChunk:
    text: str
    section_heading: str
    chunk_index: int
    is_table: bool
    figure_paths: list[str] = field(default_factory=list)
    page_number: int = -1


def _format_table_chunk(section_heading: str, headers: list[str], rows: list[list[str]]) -> str:
    lines = [f"[Tabelle: {section_heading}]"]
    if headers:
        lines.append("Spalten: " + ", ".join(headers))
    for row in rows:
        lines.append(" | ".join(str(c) for c in row))
    return "\n".join(lines)


def _table_to_chunks(table: "TableBlock", config: "ChunkingConfig") -> list[str]:
    """Format a TableBlock as one or more text chunks. Header row repeats in each split."""
    single = _format_table_chunk(table.section_heading, table.headers, table.rows)
    if len(single) <= config.max_chunk_chars or not table.rows:
        return [single]
    # Split by row groups, repeating header in each part
    chunks: list[str] = []
    current_rows: list[list[str]] = []
    for row in table.rows:
        current_rows.append(row)
        if len(_format_table_chunk(table.section_heading, table.headers, current_rows)) > config.max_chunk_chars:
            if len(current_rows) > 1:
                chunks.append(_format_table_chunk(table.section_heading, table.headers, current_rows[:-1]))
                current_rows = [row]
            else:
                chunks.append(_format_table_chunk(table.section_heading, table.headers, current_rows))
                current_rows = []
    if current_rows:
        chunks.append(_format_table_chunk(table.section_heading, table.headers, current_rows))
    return chunks if chunks else [single]


def chunk_by_structure(
    section_tree: list["SectionNode"],
    tables: list["TableBlock"],
    config: "ChunkingConfig",
) -> list[StructuredChunk]:
    """Chunk a document by section boundaries using a Docling section tree.

    Rules (Supplement S-03):
    - Content <= max_chunk_chars → one chunk per section.
    - Content > max_chunk_chars → split with TextChunker within the section only.
    - Tables → always single chunk (split by row group if oversized).
    - Section heading prepended to every chunk from that section.
    - Figures noted in chunk metadata for S-04.
    """
    from collections import defaultdict

    tables_by_section: dict[str, list] = defaultdict(list)
    for t in tables:
        tables_by_section[t.section_heading].append(t)

    chunker = TextChunker(config)
    result: list[StructuredChunk] = []
    idx_counter = [0]

    def _emit(text: str, heading: str, figures: list[str], is_table: bool) -> None:
        result.append(StructuredChunk(
            text=text,
            section_heading=heading,
            chunk_index=idx_counter[0],
            is_table=is_table,
            figure_paths=figures,
            page_number=-1,
        ))
        idx_counter[0] += 1

    def _process(node: "SectionNode") -> None:
        heading = node.heading
        content = node.content.strip() if node.content else ""
        figures = list(node.figures)

        if content:
            if len(content) <= config.max_chunk_chars:
                _emit(f"{heading}\n\n{content}" if heading else content, heading, figures, False)
            else:
                for sub in chunker.chunk(content):
                    _emit(f"{heading}\n\n{sub}" if heading else sub, heading, figures, False)

        for table in tables_by_section.get(heading, []):
            for table_text in _table_to_chunks(table, config):
                _emit(table_text, heading, figures, True)

        for child in node.children:
            _process(child)

    for node in section_tree:
        _process(node)

    return result


@dataclass
class ChunkingConfig:
    """Defaults come from settings, never from a literal here.

    They used to be their own numbers, and they drifted: this dataclass said
    3000 while the measured ceiling (Ollama audit 2026-07-30) was 4500. A
    second opinion about the embedder's window is worth nothing — the window
    is one fact. See app/core/config.py for what was measured and why.
    """
    chunk_size: int = field(default_factory=lambda: settings.chunk_size)
    chunk_overlap: int = field(default_factory=lambda: settings.chunk_overlap)
    min_chunk_size: int = field(default_factory=lambda: settings.min_chunk_size)
    max_chunk_chars: int = field(default_factory=lambda: settings.max_chunk_chars)


@dataclass
class _Part:
    """A piece of the document on its way to becoming a chunk.

    ``atomic`` marks a piece that already carries its own caption and whose
    line boundaries are load-bearing: table rows and label/value rows. Those
    must not be merged with their neighbours and must never receive the
    character-level overlap, which is what produced a chunk starting with a
    bare ``EUR`` and another starting mid-label.
    """
    text: str
    atomic: bool = False


class TextChunker:
    def __init__(self, config: ChunkingConfig | None = None):
        self.config = config or ChunkingConfig()

    def chunk(self, text: str) -> list[str]:
        text = self._normalize_whitespace(text.strip())
        if not text:
            return []
        paragraphs = self._split_paragraphs(text)
        return self._merge_into_chunks(paragraphs)

    # ── normalisation ─────────────────────────────────────────────────────────

    def _normalize_whitespace(self, text: str) -> str:
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        text = re.sub(r'[ \t]+', ' ', text)
        text = re.sub(r'\n{3,}', '\n\n', text)
        return text

    # ── paragraph split ───────────────────────────────────────────────────────

    def _split_paragraphs(self, text: str) -> list[_Part]:
        raw = re.split(r'\n{2,}', text)
        parts: list[_Part] = []
        section_header = ""
        for block in raw:
            block = block.strip()
            if not block:
                continue
            if self._is_table(block):
                parts.extend(self._chunk_table(block, section_header))
                continue
            if self._is_record_block(block):
                parts.extend(self._chunk_record_block(block, section_header))
                continue
            if self._is_section_header(block):
                section_header = block
            if len(block) <= self.config.chunk_size:
                parts.append(_Part(block))
            else:
                parts.extend(_Part(s) for s in self._split_sentences(block))
        return parts

    # ── table chunking ────────────────────────────────────────────────────────

    def _is_table(self, block: str) -> bool:
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        return len(lines) >= 2 and sum(1 for l in lines if '|' in l) >= len(lines) - 1

    def _is_section_header(self, block: str) -> bool:
        return '\n' not in block.strip() and len(block.strip()) <= 120

    def _is_record_block(self, block: str) -> bool:
        """A run of rows that each end in a figure — a table without pipes.

        Docling hands most of the user's PDF tables over as plain lines, so the
        pipe test above never fired on them and they were split like prose.
        """
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if len(lines) < _MIN_RECORD_LINES:
            return False
        records = sum(1 for line in lines if _RECORD_LINE_RE.match(line))
        return records >= max(3, int(len(lines) * _RECORD_LINE_SHARE))

    def _split_caption(self, lines: list[str]) -> tuple[list[str], list[str]]:
        """Peel the heading lines off the top of a block of rows."""
        caption: list[str] = []
        index = 0
        while (
            index < len(lines)
            and len(caption) < _MAX_CAPTION_LINES
            and not _RECORD_LINE_RE.match(lines[index])
        ):
            caption.append(lines[index])
            index += 1
        return caption, lines[index:]

    def _group_rows(self, caption: list[str], rows: list[str]) -> list[_Part]:
        """Fill chunks with whole rows, repeating the caption in each one.

        Splitting at a line boundary is the entire point: a row cut in half
        leaves a figure whose label is in another chunk, which is BUG-F01.
        """
        head = "\n".join(caption)
        overhead = len(head) + 1 if head else 0
        budget = max(self.config.chunk_size - overhead, 1)

        def _emit(group: list[str]) -> _Part:
            body = "\n".join(group)
            return _Part(f"{head}\n{body}" if head else body, atomic=True)

        parts: list[_Part] = []
        current: list[str] = []
        for row in rows:
            if not current and len(row) + overhead > self.config.max_chunk_chars:
                # One row longer than the hard ceiling. Nothing can keep it
                # whole; splitting it is the lesser damage and it is rare.
                parts.extend(_emit([piece]) for piece in self._split_hard(row))
                continue
            candidate = current + [row]
            if current and len("\n".join(candidate)) > budget:
                parts.append(_emit(current))
                current = [row]
            else:
                current = candidate
        if current:
            parts.append(_emit(current))
        return parts

    def _chunk_record_block(self, block: str, section_header: str) -> list[_Part]:
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        caption, rows = self._split_caption(lines)
        if not caption and section_header:
            caption = [section_header]
        if not rows:
            return [_Part(block)]
        return self._group_rows(caption, rows)

    def _chunk_table(self, block: str, section_header: str) -> list[_Part]:
        lines = [l for l in block.splitlines() if l.strip()]
        if not lines:
            return [_Part(block)]
        header_row = lines[0]
        data_rows = [l for l in lines[1:] if not _TABLE_SEP_RE.match(l)]
        if not data_rows:
            return [_Part(block)]
        caption = [section_header, header_row] if section_header else [header_row]
        return self._group_rows(caption, data_rows)

    # ── sentence split ────────────────────────────────────────────────────────

    def _split_sentences(self, text: str) -> list[str]:
        # Replace abbreviation dots with a placeholder to suppress false splits.
        protected = _ABBREV_RE.sub(lambda m: m.group(0).replace('.', '\x00'), text)
        raw = _SENT_SPLIT_RE.split(protected)
        sentences = [s.replace('\x00', '.') for s in raw]

        result: list[str] = []
        current = ""
        for s in sentences:
            if len(current) + len(s) < self.config.chunk_size:
                current = (current + " " + s).strip()
            else:
                if current:
                    result.append(current)
                if len(s) > self.config.chunk_size:
                    result.extend(self._split_hard(s))
                    current = ""
                else:
                    current = s
        if current:
            result.append(current)
        return result

    # ── hard character split (last resort) ────────────────────────────────────

    def _split_hard(self, text: str) -> list[str]:
        """Split at chunk_size boundary, snapping to the nearest word boundary."""
        parts: list[str] = []
        start = 0
        size = self.config.chunk_size
        while start < len(text):
            end = start + size
            if end >= len(text):
                parts.append(text[start:])
                break
            snap = text.rfind(' ', start, end)
            if snap <= start:
                snap = end
            parts.append(text[start:snap].strip())
            start = snap
        return [p for p in parts if p]

    # ── merge into chunks ─────────────────────────────────────────────────────

    def _merge_into_chunks(self, parts: list[_Part]) -> list[str]:
        chunks: list[str] = []
        current = ""

        for item in parts:
            part = item.text

            # An atomic part is already a finished chunk: it carries its own
            # caption and its rows are whole. Merging it would append rows
            # belonging to a different table; overlapping it would paste a
            # mid-word tail in front of a figure. Both were real defects.
            if item.atomic:
                if current and len(current) >= self.config.min_chunk_size:
                    chunks.append(current)
                elif current and chunks:
                    chunks[-1] = (chunks[-1] + "\n\n" + current).strip()
                elif current:
                    chunks.append(current)
                current = ""
                chunks.append(part)
                continue

            # Hard ceiling: split any oversized part before considering it for merge.
            if len(part) > self.config.max_chunk_chars:
                if current and len(current) >= self.config.min_chunk_size:
                    chunks.append(current)
                current = ""
                for sub in self._split_hard(part):
                    sub = sub.strip()
                    if len(sub) >= self.config.min_chunk_size:
                        chunks.append(sub)
                continue

            if len(current) + len(part) + 2 <= self.config.chunk_size:
                current = (current + "\n\n" + part).strip() if current else part
            else:
                if current and len(current) >= self.config.min_chunk_size:
                    chunks.append(current)

                if self.config.chunk_overlap > 0 and current:
                    overlap = self._word_boundary_overlap(current, self.config.chunk_overlap)
                    current = (overlap + "\n\n" + part).strip()
                else:
                    current = part

        if current and len(current) >= self.config.min_chunk_size:
            chunks.append(current)
        elif current:
            # Trailing fragment below min_chunk_size — rescue options in priority order:
            # 1. Append to last chunk if it fits within the hard ceiling.
            # 2. Keep as sole chunk if this is the only content (never drop all content).
            if chunks and len(chunks[-1]) + len(current) + 2 <= self.config.max_chunk_chars:
                chunks[-1] = (chunks[-1] + "\n\n" + current).strip()
            elif not chunks:
                chunks.append(current)

        return chunks

    # ── overlap helper ────────────────────────────────────────────────────────

    def _word_boundary_overlap(self, text: str, overlap_chars: int) -> str:
        """Return up to overlap_chars from the end of text, snapped forward to a word boundary."""
        if len(text) <= overlap_chars:
            return text
        start = len(text) - overlap_chars
        snap = text.find(' ', start)
        if snap == -1 or snap >= len(text):
            snap = start
        return text[snap:].strip()
