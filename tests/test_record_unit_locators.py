from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from parsecore.api_payloads import _structured_records, _structured_tables
from parsecore.excel_parser import ExcelParser
from parsecore.models import Block, BlockType, ParseRequest


def table_block(rows, **metadata):
    return Block(
        block_id="table", doc_id="ledger", type=BlockType.TABLE, content="",
        metadata={"cells": rows, **metadata},
    )


class RecordUnitLocatorTests(unittest.TestCase):
    @unittest.skipUnless(find_spec("openpyxl"), "openpyxl not installed")
    def test_offset_spreadsheet_fields_match_workbook(self):
        from openpyxl import Workbook, load_workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "Operations"
        sheet["C4"] = "Ledger"
        sheet.merge_cells("C4:F4")
        for col, values in enumerate([
            ("Engine serial", "DEMO-03"), ("Reading date", "2026-06-30"),
            ("TSN (h)", 1200), ("CSN (cycles)", 711),
        ], 3):
            for row, value in enumerate(values, 5):
                sheet.cell(row, col, value)
        with TemporaryDirectory() as workspace:
            path = Path(workspace) / "ledger.xlsx"
            book.save(path)
            parser = ExcelParser(media_types=[], extensions=[".xlsx"])
            blocks = parser.parse(ParseRequest(doc_id="ledger", file_path=str(path)))
            original = load_workbook(path)
        tables = _structured_tables(tuple(blocks), doc_id="ledger")
        table, = tables
        self.assertEqual(table["cell_range"], "C5:F6")
        self.assertEqual(table["column_units"], [None, None, "h", "cycles"])
        self.assertNotIn("unit", table)
        record, = _structured_records(tables=tables, quality_signals=[])
        self.assertNotIn("unit", record)
        self.assertEqual(record["field_units"], {"TSN (h)": "h", "CSN (cycles)": "cycles"})
        for name, address in zip(record["fields"], ["C6", "D6", "E6", "F6"], strict=True):
            locator = record["field_locators"][name]
            self.assertEqual(locator, {"sheet_name": "Operations", "cell": address})
            value = original[locator["sheet_name"]][locator["cell"]].value
            self.assertEqual(str(value), record["fields"][name])

    def test_only_header_levels_supply_units_and_duplicate_names_stay_aligned(self):
        block = table_block([
            ["Time (h)", "Time (h)", "Note"],
            ["Start", "Start", "(a)"],
            ["2", "3", "Text (cycles)"],
        ], header_rows=2, sheet_name="Data", cell_range="Z9:AB11")
        tables = _structured_tables((block,), doc_id="ledger")
        row, = _structured_records(tables=tables, quality_signals=[])
        self.assertEqual(row["unit"], "h")
        self.assertEqual(row["field_units"], {"Time (h) Start": "h", "Time (h) Start_2": "h"})
        self.assertEqual(row["field_locators"]["Time (h) Start_2"]["cell"], "AA11")

    def test_no_locator_or_unit_from_insufficient_evidence(self):
        block = table_block([["Title", "Reading (h)"]], header_rows=0, sheet_name="Data", cell_range="A1:A1")
        tables = _structured_tables((block,), doc_id="ledger")
        row, = _structured_records(tables=tables, quality_signals=[])
        for key in ("unit", "field_units", "field_locators"):
            self.assertNotIn(key, row)

    def test_merged_values_point_to_original_cell(self):
        block = table_block(
            [["Serial", "TSN (h)"], ["DEMO", "1"], ["", "2"]],
            sheet_name="Data", cell_range="C5:D7",
            merged_cells=[{"row_index": 1, "col_index": 0, "row_span": 2, "col_span": 1}],
        )
        tables = _structured_tables((block,), doc_id="ledger")
        first, second = _structured_records(tables=tables, quality_signals=[])
        self.assertEqual(first["fields"]["Serial"], second["fields"]["Serial"])
        self.assertEqual(second["field_locators"]["Serial"]["cell"], "C6")
        self.assertEqual(second["field_locators"]["TSN (h)"]["cell"], "D7")

    def test_continued_columns_merge_units_with_fields(self):
        blocks = tuple(
            table_block([["Part", label], ["P1", "7"]], page=page,
                        continuation_group_id="group", continuation_kind="column_continuation")
            for page, label in enumerate(("Time (h)", "Count (cycles)"), 1)
        )
        tables = _structured_tables(blocks, doc_id="ledger")
        record, = _structured_records(tables=tables, quality_signals=[])
        self.assertNotIn("unit", record)
        self.assertEqual(record["field_units"], {"Time (h)": "h", "Count (cycles)": "cycles"})
