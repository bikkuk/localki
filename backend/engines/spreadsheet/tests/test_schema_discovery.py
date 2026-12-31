import unittest

from engines.spreadsheet.snapshot import (
    _classify_total_kind,
    _compose_canonical_fact_label,
    _contains_period_marker,
    _derive_canonical_fact_rows,
    _derive_period_context,
    _derive_section_title,
    _normalize_fact_label,
    _normalize_period_semantics,
    _select_fact_header_cell,
)


class TotalKindClassificationTest(unittest.TestCase):
    def test_named_section_row_with_empty_label_and_header_stays_non_total(self) -> None:
        value_cell = {
            "cell_ref": "F13",
            "normalized_number": 90000.0,
            "font_bold": 1,
            "formula_text": "=SUM(F10:F12)",
            "raw_value_text": "",
            "cached_value_text": "",
        }
        row_cells = [value_cell]

        total_kind = _classify_total_kind(
            label_text="",
            header_text="",
            section_title="Sonstige Betriebliche Erlöse / Erlösschmälerungen",
            block_caption="",
            row_cells=row_cells,
            value_cell=value_cell,
        )

        self.assertEqual(total_kind, "")

    def test_total_named_section_with_empty_label_and_header_becomes_section_total(self) -> None:
        value_cell = {
            "cell_ref": "J35",
            "normalized_number": 0.0,
            "font_bold": 1,
            "formula_text": "=SUM(J10:J34)",
            "raw_value_text": "",
            "cached_value_text": "",
        }
        row_cells = [value_cell]

        total_kind = _classify_total_kind(
            label_text="",
            header_text="",
            section_title="Summe Kosten",
            block_caption="",
            row_cells=row_cells,
            value_cell=value_cell,
        )

        self.assertEqual(total_kind, "section_total")

    def test_gesamt_section_unit_header_with_empty_label_becomes_section_total(self) -> None:
        value_cell = {
            "cell_ref": "P57",
            "normalized_number": 132000.0,
            "font_bold": 1,
            "formula_text": "=P10",
            "raw_value_text": "",
            "cached_value_text": "",
        }
        row_cells = [value_cell]

        total_kind = _classify_total_kind(
            label_text="",
            header_text="Euro",
            section_title="(3) Kombimodell gesamt | Anteil Std-V | Anteil WDL-V",
            block_caption="",
            row_cells=row_cells,
            value_cell=value_cell,
        )

        self.assertEqual(total_kind, "section_total")

    def test_subtotal_named_section_with_empty_label_becomes_subtotal(self) -> None:
        value_cell = {
            "cell_ref": "H22",
            "normalized_number": 4500.0,
            "font_bold": 1,
            "formula_text": "=SUM(H18:H21)",
            "raw_value_text": "",
            "cached_value_text": "",
        }
        row_cells = [value_cell]

        total_kind = _classify_total_kind(
            label_text="",
            header_text="EUR",
            section_title="Zwischensumme Personalaufwand",
            block_caption="",
            row_cells=row_cells,
            value_cell=value_cell,
        )

        self.assertEqual(total_kind, "subtotal")


class PeriodNormalizationTest(unittest.TestCase):
    @staticmethod
    def _cell(
        cell_ref: str,
        row_index: int,
        column_index: int,
        raw_value_text: str,
        *,
        cached_value_text: str = "",
        formula_text: str = "",
        normalized_number=None,
    ) -> dict:
        return {
            "cell_ref": cell_ref,
            "row_index": row_index,
            "column_index": column_index,
            "raw_value_text": raw_value_text,
            "cached_value_text": cached_value_text or raw_value_text,
            "formula_text": formula_text,
            "normalized_number": normalized_number,
            "merged_range": "",
        }

    def test_unicode_german_month_name_is_detected_and_normalized(self) -> None:
        period_text = "M\u00e4rz 2025"
        self.assertTrue(_contains_period_marker(period_text))
        self.assertEqual(
            _normalize_period_semantics(period_text=period_text),
            ("month", "2025_m03"),
        )

    def test_unicode_german_yearly_marker_is_detected_and_normalized(self) -> None:
        period_text = "j\u00e4hrlich"
        self.assertTrue(_contains_period_marker(period_text))
        self.assertEqual(
            _normalize_period_semantics(period_text=period_text, section_title="FY 2024"),
            ("year", "year"),
        )

    def test_unicode_german_half_year_marker_is_detected_and_normalized(self) -> None:
        period_text = "halbj\u00e4hrlich"
        self.assertTrue(_contains_period_marker(period_text))
        self.assertEqual(
            _normalize_period_semantics(period_text=period_text, section_title="2024"),
            ("half_year", "half_year"),
        )

    def test_short_fiscal_year_tokens_preserve_year_specific_period_keys(self) -> None:
        self.assertTrue(_contains_period_marker("FY24"))
        self.assertEqual(
            _normalize_period_semantics(period_text="FY24"),
            ("year", "2024"),
        )
        self.assertEqual(
            _normalize_period_semantics(period_text="Q1 FY24"),
            ("quarter", "2024_q1"),
        )

    def test_financial_sample_month_number_refines_from_same_row_date_context(self) -> None:
        header_cell = self._cell("N1", 1, 14, "Month Number")
        value_cell = self._cell("N2", 2, 14, "1", normalized_number=1.0)
        row_cells = [
            self._cell("M2", 2, 13, "2014-01-01 00:00:00"),
            value_cell,
            self._cell("O2", 2, 15, "January"),
            self._cell("P2", 2, 16, "2014"),
        ]
        block_cells = [header_cell, *row_cells]
        block_row = ("", "", "", "block_1", "", 1, 2, 13, 16, "", "")

        period_text, _, year_hint, quarter_hint, period_context_text = _derive_period_context(
            value_cell=value_cell,
            label_cell=None,
            label_text="None",
            header_cell=header_cell,
            block_cells=block_cells,
            row_cells=row_cells,
            sheet_cells=block_cells,
            region_rows=[],
            block_row=block_row,
            section_title="Segment | Country | Product",
            block_caption="",
        )
        period_grain, period_key = _normalize_period_semantics(
            period_text=period_text,
            context_text=period_context_text,
            label_text="None",
            header_text="Month Number",
            section_title="Segment | Country | Product",
            year_hint=year_hint,
            quarter_hint=quarter_hint,
        )

        self.assertEqual(period_text, "Month Number")
        self.assertIn("2014-01-01 00:00:00", period_context_text)
        self.assertEqual((period_grain, period_key), ("month", "2014_m01"))

    def test_tax_calculator_year_formula_prefers_cached_year_value(self) -> None:
        value_cell = self._cell(
            "M8",
            8,
            13,
            "=YEAR",
            cached_value_text="2025",
            formula_text="=YEAR",
            normalized_number=2025.0,
        )
        prior_formula_cell = self._cell(
            "M7",
            7,
            13,
            "=YEAR",
            cached_value_text="2025",
            formula_text="=YEAR",
        )
        row_cells = [
            value_cell,
            self._cell("N8", 8, 14, " ,ending"),
        ]
        block_cells = [prior_formula_cell, *row_cells]
        block_row = ("", "", "", "block_2", "", 7, 8, 13, 14, "", "")

        period_text, _, year_hint, quarter_hint, period_context_text = _derive_period_context(
            value_cell=value_cell,
            label_cell=None,
            label_text="",
            header_cell=None,
            block_cells=block_cells,
            row_cells=row_cells,
            sheet_cells=block_cells,
            region_rows=[],
            block_row=block_row,
            section_title="",
            block_caption="",
        )
        period_grain, period_key = _normalize_period_semantics(
            period_text=period_text,
            context_text=period_context_text,
            year_hint=year_hint,
            quarter_hint=quarter_hint,
        )

        self.assertEqual(period_text, "2025")
        self.assertEqual((period_grain, period_key), ("year", "2025"))

    def test_section_only_year_hint_does_not_force_specific_keys(self) -> None:
        self.assertEqual(
            _normalize_period_semantics(period_text="January", section_title="FY 2024"),
            ("month", "m01"),
        )
        self.assertEqual(
            _normalize_period_semantics(section_title="FY 2024", year_hint="2024"),
            ("year", "year"),
        )

    def test_decimal_measure_text_does_not_count_as_year_cue(self) -> None:
        period_text = "1912.3500000000004"
        self.assertFalse(_contains_period_marker(period_text))
        self.assertEqual(_normalize_period_semantics(period_text=period_text), ("", ""))

    def test_deep_numeric_year_like_data_row_is_not_used_as_header(self) -> None:
        header_cell = self._cell("I1", 1, 9, "Discounts")
        numeric_data_cell = self._cell("I422", 422, 9, "1917")

        selected = _select_fact_header_cell(
            [header_cell, numeric_data_cell],
            value_column=9,
            value_row=423,
            min_row=1,
        )

        self.assertIsNotNone(selected)
        self.assertEqual(selected["cell_ref"], "I1")

    def test_unit_only_same_column_header_does_not_beat_merged_business_header(self) -> None:
        merged_header = self._cell("E1", 1, 5, "Revenue")
        merged_header["merged_range"] = "E1:H1"
        unit_header = self._cell("F2", 2, 6, "EUR")

        selected = _select_fact_header_cell(
            [merged_header, unit_header],
            value_column=6,
            value_row=3,
            min_row=1,
        )

        self.assertIsNotNone(selected)
        self.assertEqual(selected["cell_ref"], "E1")

    def test_prior_row_numeric_measure_does_not_override_same_row_period_cues(self) -> None:
        value_cell = self._cell("E4", 4, 5, "2852", normalized_number=2852.0)
        row_cells = [
            self._cell("D4", 4, 4, "Low"),
            value_cell,
            self._cell("M4", 4, 13, "2014-12-01 00:00:00"),
            self._cell("N4", 4, 14, "12"),
            self._cell("O4", 4, 15, "December"),
            self._cell("P4", 4, 16, "2014"),
        ]
        block_cells = [
            self._cell("E1", 1, 5, "Units Sold"),
            self._cell("M1", 1, 13, "Date"),
            self._cell("N1", 1, 14, "Month Number"),
            self._cell("O1", 1, 15, "Month Name"),
            self._cell("P1", 1, 16, "Year"),
            self._cell("E3", 3, 5, "1916"),
            *row_cells,
        ]
        block_row = ("", "", "", "block_3", "", 1, 4, 4, 16, "", "")

        period_text, _, year_hint, quarter_hint, period_context_text = _derive_period_context(
            value_cell=value_cell,
            label_cell=self._cell("D4", 4, 4, "Low"),
            label_text="Low",
            header_cell=self._cell("E1", 1, 5, "Units Sold"),
            block_cells=block_cells,
            row_cells=row_cells,
            sheet_cells=block_cells,
            region_rows=[],
            block_row=block_row,
            section_title="Segment | Country | Product",
            block_caption="",
        )
        period_grain, period_key = _normalize_period_semantics(
            period_text=period_text,
            context_text=period_context_text,
            label_text="Low",
            header_text="Units Sold",
            section_title="Segment | Country | Product",
            year_hint=year_hint,
            quarter_hint=quarter_hint,
        )

        self.assertNotEqual(period_text, "1916")
        self.assertEqual((period_grain, period_key), ("month", "2014_m12"))

    def test_same_row_numeric_measure_does_not_beat_explicit_period_columns(self) -> None:
        value_cell = self._cell("F4", 4, 6, "10", normalized_number=10.0)
        row_cells = [
            self._cell("D4", 4, 4, "Low"),
            self._cell("E4", 4, 5, "1916"),
            value_cell,
            self._cell("M4", 4, 13, "2014-12-01 00:00:00"),
            self._cell("N4", 4, 14, "12"),
            self._cell("O4", 4, 15, "December"),
            self._cell("P4", 4, 16, "2014"),
        ]
        block_cells = [
            self._cell("F1", 1, 6, "Manufacturing Price"),
            self._cell("M1", 1, 13, "Date"),
            self._cell("N1", 1, 14, "Month Number"),
            self._cell("O1", 1, 15, "Month Name"),
            self._cell("P1", 1, 16, "Year"),
            *row_cells,
        ]
        block_row = ("", "", "", "block_4", "", 1, 4, 4, 16, "", "")

        period_text, _, year_hint, quarter_hint, period_context_text = _derive_period_context(
            value_cell=value_cell,
            label_cell=self._cell("D4", 4, 4, "Low"),
            label_text="Low",
            header_cell=self._cell("F1", 1, 6, "Manufacturing Price"),
            block_cells=block_cells,
            row_cells=row_cells,
            sheet_cells=block_cells,
            region_rows=[],
            block_row=block_row,
            section_title="Segment | Country | Product",
            block_caption="",
        )
        period_grain, period_key = _normalize_period_semantics(
            period_text=period_text,
            context_text=period_context_text,
            label_text="Low",
            header_text="Manufacturing Price",
            section_title="Segment | Country | Product",
            year_hint=year_hint,
            quarter_hint=quarter_hint,
        )

        self.assertNotEqual(period_text, "1916")
        self.assertEqual((period_grain, period_key), ("month", "2014_m12"))


class SectionInheritanceTest(unittest.TestCase):
    def test_left_aligned_title_band_is_inherited_without_column_overlap(self) -> None:
        block_row = ("", "", "", "block_1", "", 3, 6, 5, 8, "", "")
        current_region = ("", "", "", "block_1__region", "block_1", "data_region", "E3", 3, 6, 5, 8, "")
        title_region = (
            "",
            "",
            "",
            "title_band_1",
            "block_title",
            "title_band",
            "A1",
            1,
            1,
            1,
            2,
            "Operating Expenses",
        )

        section_title = _derive_section_title(
            block_row,
            current_region,
            [current_region, title_region],
            [],
        )

        self.assertEqual(section_title, "Operating Expenses")


class CanonicalFactGuardTest(unittest.TestCase):
    def test_unit_only_row_with_section_context_is_not_emitted_as_canonical_fact(self) -> None:
        header_cell = {
            "cell_ref": "E1",
            "row_index": 1,
            "column_index": 5,
            "raw_value_text": "Euro",
            "cached_value_text": "Euro",
            "formula_text": "",
            "normalized_number": None,
            "merged_range": "",
        }
        value_cell = {
            "cell_ref": "E2",
            "row_index": 2,
            "column_index": 5,
            "raw_value_text": "1500",
            "cached_value_text": "1500",
            "formula_text": "",
            "normalized_number": 1500.0,
            "merged_range": "",
        }
        block_row = ("", "", "", "block_1", "", 1, 2, 5, 5, 2, "")
        region_row = (
            "",
            "",
            "",
            "region_1",
            "block_1",
            "data_region",
            "E1",
            1,
            2,
            5,
            5,
            "Fremdleistung",
            0,
            0,
            0.0,
            0.0,
            0.0,
            0.8,
            "",
        )

        rows = _derive_canonical_fact_rows(
            file_path="example.xlsx",
            file_name="example.xlsx",
            sheet_name="Sheet1",
            sheet_cells=[header_cell, value_cell],
            block_rows=[block_row],
            region_rows=[region_row],
        )

        self.assertEqual(rows, [])

    def test_helper_header_kontrolle_is_not_emitted_as_canonical_fact(self) -> None:
        header_cell = {
            "cell_ref": "F1",
            "row_index": 1,
            "column_index": 6,
            "raw_value_text": "Kontrolle",
            "cached_value_text": "Kontrolle",
            "formula_text": "",
            "normalized_number": None,
            "merged_range": "",
        }
        value_cell = {
            "cell_ref": "F2",
            "row_index": 2,
            "column_index": 6,
            "raw_value_text": "1",
            "cached_value_text": "1",
            "formula_text": "",
            "normalized_number": 1.0,
            "merged_range": "",
        }
        label_cell = {
            "cell_ref": "E2",
            "row_index": 2,
            "column_index": 5,
            "raw_value_text": "",
            "cached_value_text": "",
            "formula_text": "",
            "normalized_number": None,
            "merged_range": "",
        }
        block_row = ("", "", "", "block_2", "", 1, 2, 5, 6, 3, "")
        region_row = (
            "",
            "",
            "",
            "region_2",
            "block_2",
            "data_region",
            "E1",
            1,
            2,
            5,
            6,
            "Revenue Review",
            0,
            0,
            0.0,
            0.0,
            0.0,
            0.8,
            "",
        )

        rows = _derive_canonical_fact_rows(
            file_path="example.xlsx",
            file_name="example.xlsx",
            sheet_name="Sheet1",
            sheet_cells=[header_cell, label_cell, value_cell],
            block_rows=[block_row],
            region_rows=[region_row],
        )

        self.assertEqual(rows, [])


class CanonicalLabelMappingTest(unittest.TestCase):
    def test_section_number_prefix_does_not_change_canonical_label(self) -> None:
        self.assertEqual(
            _compose_canonical_fact_label(label_text="Revenue", section_title="(3) Inland Sales"),
            _compose_canonical_fact_label(label_text="Revenue", section_title="Inland Sales"),
        )
        self.assertEqual(_normalize_fact_label("2024 Revenue"), "2024 revenue")


if __name__ == "__main__":
    unittest.main()
