"""BUG-F01 and BUG-F06: a figure must never outlive its own label.

The user asked for the Rueckstellung. The app answered 48.000 EUR — the
Gewerbesteuer provision, a different row of the same table. The correct figure
was 73.000. Nothing hallucinated: the chunker cut the provision table at a
character offset, so a chunk began mid-line with a figure whose category had
been left in the previous chunk, and retrieval had no way to know.

Measured on the chunker before this change, on a 60-row provision block:

    chunk 1 begins  'EUR\\nSonstige betriebliche Aufwendungen Position 17 ...'
    chunk 2 begins  'Position 36 37.000,00 EUR\\n...'

``Position 36 37.000,00`` reads like a whole row and is not one — the words
that say WHICH position are in chunk 1. The section caption ``Rueckstellungen``
appeared only in chunk 0, so three of four chunks did not know what table they
came from. That is BUG-F01, and BUG-F06's Hebesatz table is the same cut with a
column header instead of a row header.

The contract this file pins:

1. A run of label/value lines is split at LINE boundaries, never inside a line.
2. Every chunk of such a block repeats the block's caption.
3. A multi-column block repeats its column-header line.
4. None of this may fire on ordinary prose, which must still chunk by sentence.
"""

from __future__ import annotations

import re
import unittest

from core.ai_core.memory.chunking import ChunkingConfig, TextChunker

_FIGURE = re.compile(r"\d[\d.]*,\d{2}")


def _provision_block(rows: int = 60) -> str:
    lines = ["Rueckstellungen"]
    for index in range(rows):
        lines.append(
            f"Sonstige betriebliche Aufwendungen Position {index:02d} {index + 1}.000,00 EUR"
        )
    lines.append("Gewerbesteuer-Rueckstellung 48.000,00 EUR")
    lines.append("Steuerrueckstellungen gesamt 73.000,00 EUR")
    return "\n".join(lines)


class LabelSurvivesTheCutTest(unittest.TestCase):
    def setUp(self):
        self.chunks = TextChunker(ChunkingConfig()).chunk(_provision_block())

    def test_no_chunk_starts_in_the_middle_of_a_row(self):
        # The defect, stated directly: a chunk whose first line carries a
        # figure but lost the words in front of it.
        for chunk in self.chunks:
            first = chunk.splitlines()[0].strip()
            self.assertFalse(
                first.startswith(("EUR", "Position ")),
                f"chunk begins mid-row: {first!r}",
            )

    def test_every_figure_keeps_the_words_that_name_it(self):
        for chunk in self.chunks:
            for line in chunk.splitlines():
                if not _FIGURE.search(line):
                    continue
                label = _FIGURE.split(line)[0].strip()
                self.assertTrue(
                    label, f"figure without a label on its line: {line!r}"
                )

    def test_the_two_provisions_are_never_confusable(self):
        # The two rows the user's question turned on must each survive whole, on
        # one line, with the word that distinguishes them. 48.000,00 also
        # occurs as an unrelated position further up — that is fine, and is
        # exactly why the distinguishing word has to travel with the figure.
        joined = "\n".join(self.chunks)
        self.assertIn("Gewerbesteuer-Rueckstellung 48.000,00 EUR", joined)
        self.assertIn("Steuerrueckstellungen gesamt 73.000,00 EUR", joined)

    def test_every_chunk_names_the_table_it_came_from(self):
        for chunk in self.chunks:
            self.assertIn("Rueckstellungen", chunk)

    def test_nothing_is_lost(self):
        joined = "\n".join(self.chunks)
        self.assertIn("Gewerbesteuer-Rueckstellung 48.000,00 EUR", joined)
        self.assertIn("Steuerrueckstellungen gesamt 73.000,00 EUR", joined)
        for index in range(60):
            self.assertIn(f"Position {index:02d} {index + 1}.000,00 EUR", joined)

    def test_the_ceiling_still_holds(self):
        config = ChunkingConfig()
        for chunk in self.chunks:
            self.assertLessEqual(len(chunk), config.max_chunk_chars)


class ColumnHeaderTest(unittest.TestCase):
    """BUG-F06: the Hebesatz table, whose columns are the calculation."""

    def _hebesatz(self, rows: int = 90) -> str:
        lines = ["Zerlegung der Gewerbesteuer", "Betriebsstaette Hebesatz Gewichtung"]
        for index in range(rows):
            lines.append(f"Gemeinde {index:02d} {300 + index} 1,{index:02d}")
        return "\n".join(lines)

    def test_the_column_header_is_repeated_in_every_chunk(self):
        chunks = TextChunker(ChunkingConfig()).chunk(self._hebesatz())
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertIn("Betriebsstaette Hebesatz Gewichtung", chunk)

    def test_the_caption_above_the_header_is_kept_too(self):
        chunks = TextChunker(ChunkingConfig()).chunk(self._hebesatz())
        for chunk in chunks:
            self.assertIn("Zerlegung der Gewerbesteuer", chunk)

    def test_a_row_is_never_split_across_two_chunks(self):
        chunks = TextChunker(ChunkingConfig()).chunk(self._hebesatz())
        for index in range(90):
            row = f"Gemeinde {index:02d} {300 + index} 1,{index:02d}"
            self.assertTrue(
                any(row in chunk for chunk in chunks), f"row lost or split: {row!r}"
            )


class ProseIsUntouchedTest(unittest.TestCase):
    """The guard: this must not turn ordinary text into a table."""

    def test_long_prose_still_splits_and_gains_no_caption(self):
        sentence = (
            "Die Gesellschaft hat im Wirtschaftsjahr eine Ruecklage gebildet und "
            "diese im Folgejahr planmaessig aufgeloest. "
        )
        chunks = TextChunker(ChunkingConfig()).chunk(sentence * 40)
        self.assertGreater(len(chunks), 1)
        # Prose keeps the sentence overlap it has always had; what it must not
        # gain is a repeated caption line invented by the table path.
        for chunk in chunks:
            self.assertTrue(chunk.lstrip().startswith("Die Gesellschaft")
                            or chunk.lstrip().startswith("im Folgejahr")
                            or chunk.lstrip().startswith("diese"))

    def test_a_short_block_is_returned_whole(self):
        text = "Rueckstellungen\nGewerbesteuer 48.000,00 EUR\nKoerperschaftsteuer 9.000,00 EUR"
        chunks = TextChunker(ChunkingConfig()).chunk(text)
        self.assertEqual(1, len(chunks))
        self.assertIn("Gewerbesteuer 48.000,00 EUR", chunks[0])

    def test_a_pipe_table_keeps_its_existing_behaviour(self):
        text = "Bilanz\n\nPosten | Wert\n--- | ---\nGrundstuecke | 10.550\nVorraete | 4.200"
        chunks = TextChunker(ChunkingConfig()).chunk(text)
        joined = "\n".join(chunks)
        self.assertIn("Grundstuecke | 10.550", joined)
        self.assertIn("Posten | Wert", joined)


if __name__ == "__main__":
    unittest.main()
