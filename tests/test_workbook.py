"""Tests for workbook indexing, change review defaults, and safe saving."""

from __future__ import annotations

import datetime as dt
import shutil
import tempfile
import unittest
from pathlib import Path

import openpyxl

from timecard.card_reader import Card, PunchRow
from timecard.changes import (
    CHOICE_CARD,
    CHOICE_CLEAR,
    CHOICE_KEEP,
    build_changes,
    changes_to_updates,
)
from timecard.workbook import (
    SLOT_COLUMNS,
    WorkbookChangedError,
    WorkbookOpenError,
    ensure_workbook_closed,
    find_block,
    format_excel_value,
    index_workbook,
    normalize_name,
    parse_time,
    save_updates,
)

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_WB = ROOT / "11_Payroll Data December 1 - 15, 2026.xlsx"


class WorkbookIndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index = index_workbook(SAMPLE_WB)

    def test_finds_all_timecard_blocks(self) -> None:
        counts: dict[str, int] = {}
        for block in self.index.blocks:
            counts[block.sheet] = counts.get(block.sheet, 0) + 1
        self.assertEqual(
            counts,
            {"BD": 52, "CD": 19, "SD": 11, "CSD": 14, "BCD": 6},
        )
        self.assertEqual(len(self.index.blocks), 102)

    def test_first_block_layout_and_values(self) -> None:
        block = self.index.blocks[0]
        self.assertEqual(block.sheet, "BD")
        self.assertEqual(block.name_row, 3)
        self.assertEqual(block.name, "Adan, Margie")
        self.assertEqual(block.days[1], 5)
        self.assertEqual(block.days[15], 19)
        self.assertEqual(block.days[8], 12)
        self.assertEqual(block.display(1, 5), "09:00")
        self.assertEqual(block.display(1, 10), "19:00")
        self.assertEqual(block.display(1, 8), None)  # LUNCH OUT blank
        self.assertEqual(block.display(4, 5), "RD")  # rest-day code in TIME IN

    def test_name_lookup_normalizes_case_and_spaces(self) -> None:
        self.assertEqual(normalize_name("  ADAN,   Margie "), "adan, margie")
        matches = self.index.find("  adan, margie ")
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].name, "Adan, Margie")

    def test_duplicate_name_needs_sheet(self) -> None:
        matches = self.index.find("Gazo, Evelyn O.")
        self.assertEqual(len(matches), 2)
        with self.assertRaises(LookupError):
            find_block(self.index, employee="Gazo, Evelyn O.")
        block = find_block(self.index, employee="Gazo, Evelyn O.", sheet=matches[1].sheet)
        self.assertEqual(block.name, "Gazo, Evelyn O.")

    def test_fuzzy_suggestions(self) -> None:
        suggestions = self.index.fuzzy("Adan Margie")
        self.assertTrue(suggestions)
        self.assertEqual(suggestions[0][1].name, "Adan, Margie")

    def test_value_formatting_and_time_parsing(self) -> None:
        self.assertEqual(format_excel_value(dt.time(9, 0)), "09:00")
        self.assertIsNone(format_excel_value(None))
        self.assertEqual(format_excel_value("RD"), "RD")
        self.assertEqual(parse_time("7:55"), dt.time(7, 55))
        self.assertEqual(parse_time("17:00"), dt.time(17, 0))
        self.assertIsNone(parse_time("25:00"))
        self.assertIsNone(parse_time("abc"))


class ChangePlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index = index_workbook(SAMPLE_WB)
        cls.adan = find_block(cls.index, employee="Adan, Margie")

    def _card_with(self, *rows: PunchRow) -> Card:
        return Card(path="test.png", name="JUAN SAMPLE", number="0042", rows=list(rows))

    def test_defaults_keep_existing_values_and_fill_blanks(self) -> None:
        card = self._card_with(
            PunchRow(
                date="01/01",
                day=1,
                slots=["07:55", "12:02", "12:56", "17:00"],
                flags=[],
            )
        )
        changes, unmatched = build_changes(self.adan, card)
        self.assertEqual(unmatched, [])
        self.assertEqual(len(changes), 4)
        by_slot = {c.slot: c for c in changes}
        # TIME IN/OUT already have 09:00/19:00 -> default keep (no silent overwrite)
        self.assertEqual(by_slot[0].default_choice, CHOICE_KEEP)
        self.assertEqual(by_slot[3].default_choice, CHOICE_KEEP)
        # LUNCH columns are blank -> default fills from card
        self.assertEqual(by_slot[1].default_choice, CHOICE_CARD)
        self.assertEqual(by_slot[2].default_choice, CHOICE_CARD)

        updates = changes_to_updates(changes)
        self.assertEqual(len(updates), 2)
        self.assertEqual({u.col for u in updates}, {8, 9})
        self.assertEqual({u.new_value for u in updates}, {dt.time(12, 2), dt.time(12, 56)})

        # Explicitly choosing the card for every slot overrides existing times.
        choices = {c.key: CHOICE_CARD for c in changes}
        updates = changes_to_updates(changes, choices)
        self.assertEqual(len(updates), 4)
        by_col = {u.col: u for u in updates}
        self.assertEqual(by_col[5].new_value, dt.time(7, 55))
        self.assertEqual(by_col[5].old_display, "09:00")
        self.assertEqual(by_col[10].new_value, dt.time(17, 0))

    def test_missing_punch_never_clears_existing_by_default(self) -> None:
        card = self._card_with(
            PunchRow(
                date="01/08",
                day=8,
                slots=["07:53", "12:09", "12:50", None],
                flags=["missing punch: OUT #2"],
            )
        )
        changes, _ = build_changes(self.adan, card)
        by_slot = {c.slot: c for c in changes}
        self.assertEqual(by_slot[3].card_value, None)
        self.assertEqual(by_slot[3].excel_value, "19:00")
        self.assertEqual(by_slot[3].default_choice, CHOICE_KEEP)
        self.assertIn("missing punch: OUT #2", by_slot[3].flags)
        # Default updates contain only the blank lunch columns.
        self.assertEqual(len(changes_to_updates(changes)), 2)
        # Choosing Clear explicitly produces a clear update.
        updates = changes_to_updates(changes, {(8, 3): CHOICE_CLEAR})
        clears = [u for u in updates if u.col == 10]
        self.assertEqual(len(clears), 1)
        self.assertIsNone(clears[0].new_value)
        self.assertEqual(clears[0].old_display, "19:00")

    def test_code_rows_keep_excel_by_default(self) -> None:
        # Adan's day 4 has code "RD" in TIME IN.
        card = self._card_with(
            PunchRow(
                date="01/04",
                day=4,
                slots=["07:58", "12:01", "12:55", "17:09"],
            )
        )
        changes, _ = build_changes(self.adan, card)
        self.assertEqual(len(changes), 4)
        for change in changes:
            self.assertEqual(change.default_choice, CHOICE_KEEP)
            self.assertTrue(any("code" in flag for flag in change.flags), change.flags)
        # Default plan changes nothing on the rest-day row.
        self.assertEqual(changes_to_updates(changes), [])
        # Choosing the card explicitly still works for each cell.
        updates = changes_to_updates(
            changes, {c.key: CHOICE_CARD for c in changes}
        )
        self.assertEqual(len(updates), 4)

    def test_unmatched_day_is_reported(self) -> None:
        card = self._card_with(
            PunchRow(date="01/20", day=20, slots=["08:00", None, None, "17:00"])
        )
        changes, unmatched = build_changes(self.adan, card)
        self.assertEqual(changes, [])
        self.assertEqual(len(unmatched), 1)
        self.assertEqual(unmatched[0].day, 20)

    def test_values_equal_to_excel_are_skipped(self) -> None:
        card = self._card_with(
            PunchRow(date="01/01", day=1, slots=["09:00", None, None, "19:00"])
        )
        changes, _ = build_changes(self.adan, card)
        self.assertEqual(changes, [])


def _make_small_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "BD"
    ws["B1"] = "BPB Payroll (sample test)"
    ws["D3"] = "NAME"
    ws["E3"] = "Adan, Margie"
    ws["K3"] = "sched"
    headers = [
        "DATE", "TIME \nIN", "BREAK\nOUT", "BREAK\nIN",
        "LUNCH\nOUT", "LUNCH\nIN", "TIME \nOUT", "TRH", "CB", "LB",
    ]
    for i, header in enumerate(headers, start=4):
        ws.cell(row=4, column=i, value=header)
    dates = list(range(1, 16)) + [0]
    for offset, day in enumerate(dates):
        row = 5 + offset
        ws.cell(row=row, column=4, value=day)
        ws.cell(row=row, column=11, value=f"=(J{row}-E{row})*24-2")
    ws["E5"] = dt.time(9, 0)
    ws["J5"] = dt.time(19, 0)
    ws["N12"] = "SHW"
    ws["D21"] = "TOTAL"
    wb.save(path)


class SaveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.wb_path = self.tmp / "sample.xlsx"
        _make_small_workbook(self.wb_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_index_and_save_with_backup_and_formula_preserved(self) -> None:
        index = index_workbook(self.wb_path)
        self.assertEqual(len(index.blocks), 1)
        block = index.blocks[0]
        self.assertEqual(block.name, "Adan, Margie")
        self.assertEqual(block.days[1], 5)
        self.assertEqual(block.display(1, 5), "09:00")

        card = Card(
            path="x.png",
            name="JUAN SAMPLE",
            number="1",
            rows=[
                PunchRow(
                    date="01/01",
                    day=1,
                    slots=["07:55", "12:02", "12:56", "17:00"],
                ),
                PunchRow(
                    date="01/08",
                    day=8,
                    slots=["07:53", "12:09", "12:50", None],
                    flags=["missing punch: OUT #2"],
                ),
            ],
        )
        changes, _ = build_changes(block, card)
        # Use all card values for this test except the missing punch.
        choices = {c.key: CHOICE_CARD for c in changes if c.card_value is not None}
        updates = changes_to_updates(changes, choices)
        self.assertEqual(len(updates), 7)

        result = save_updates(self.wb_path, updates)
        self.assertEqual(result.changed, 7)
        self.assertIsNotNone(result.backup_path)
        self.assertTrue(result.backup_path.exists())
        self.assertEqual(result.backup_path.parent.name, "backups")

        # Reload the saved file and verify values and untouched formulas.
        wb = openpyxl.load_workbook(self.wb_path)
        ws = wb["BD"]
        self.assertEqual(ws["E5"].value, dt.time(7, 55))
        self.assertEqual(ws["H5"].value, dt.time(12, 2))
        self.assertEqual(ws["I5"].value, dt.time(12, 56))
        self.assertEqual(ws["J5"].value, dt.time(17, 0))
        self.assertEqual(ws["E12"].value, dt.time(7, 53))
        self.assertEqual(ws["H12"].value, dt.time(12, 9))
        self.assertEqual(ws["I12"].value, dt.time(12, 50))
        # Day 8 OUT #2 was missing on the card; old 19:00? not set in small
        # workbook, so it stays blank.
        self.assertIsNone(ws["J12"].value)
        self.assertEqual(ws["K5"].value, "=(J5-E5)*24-2")
        self.assertEqual(ws["N12"].value, "SHW")
        # Number format preserved.
        self.assertIn("h:mm", ws["E5"].number_format.lower())

        # Backup still contains the original value.
        wb_backup = openpyxl.load_workbook(result.backup_path)
        self.assertEqual(wb_backup["BD"]["E5"].value, dt.time(9, 0))
        self.assertIsNone(wb_backup["BD"]["H5"].value)

        # A fresh index sees the saved values.
        fresh = index_workbook(self.wb_path)
        self.assertEqual(fresh.blocks[0].display(1, 5), "07:55")
        self.assertEqual(fresh.blocks[0].display(1, 8), "12:02")

    def test_changed_since_review_aborts_without_touching_file(self) -> None:
        from timecard.workbook import CellUpdate

        before = self.wb_path.read_bytes()
        update = CellUpdate(
            sheet="BD", row=5, col=5, new_value=dt.time(7, 55),
            old_display="08:00", check_old=True,
        )
        with self.assertRaises(WorkbookChangedError):
            save_updates(self.wb_path, [update])
        self.assertEqual(self.wb_path.read_bytes(), before)
        self.assertFalse((self.tmp / "backups").exists())

    def test_open_in_excel_lock_gives_clear_error(self) -> None:
        lock = self.tmp / ("~$" + self.wb_path.name)
        lock.write_text("lock", encoding="utf-8")
        try:
            with self.assertRaises(WorkbookOpenError):
                ensure_workbook_closed(self.wb_path)
            from timecard.workbook import CellUpdate

            with self.assertRaises(WorkbookOpenError):
                save_updates(
                    self.wb_path,
                    [
                        CellUpdate(
                            sheet="BD", row=5, col=5,
                            new_value=dt.time(7, 55), old_display="09:00",
                        )
                    ],
                )
        finally:
            lock.unlink(missing_ok=True)

    def test_no_updates_is_a_no_op(self) -> None:
        before = self.wb_path.read_bytes()
        result = save_updates(self.wb_path, [])
        self.assertEqual(result.changed, 0)
        self.assertIsNone(result.backup_path)
        self.assertEqual(self.wb_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
