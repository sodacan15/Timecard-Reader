"""Headless smoke test for the PySide6 review window."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
except ImportError:  # pragma: no cover - optional at test time
    QApplication = None  # type: ignore[assignment]

from timecard.workbook import find_block

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_WB = ROOT / "11_Payroll Data December 1 - 15, 2026.xlsx"


@unittest.skipIf(QApplication is None, "PySide6 is not installed")
class GuiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def test_open_sample_review_and_edit(self) -> None:
        from timecard.gui import ReviewWindow
        from timecard.sessions import SessionStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = SessionStore(Path(tmp.name) / "sessions.db")
        self.addCleanup(store.close)
        window = ReviewWindow(store=store)
        try:
            window.open_workbook(str(SAMPLE_WB))
            self.assertEqual(len(window.index.blocks), 102)

            window.open_card(str(ROOT / "card_clean.png"))
            self.assertEqual(window.card_table.rowCount(), 10)
            # Card name JUAN SAMPLE is not in the workbook, so no target yet.
            self.assertIsNone(window.block)
            self.assertFalse(window.save_btn.isEnabled())

            # Choose Adan, Margie manually (as the sample demo does).
            target_index = None
            for i in range(window.target_combo.count()):
                block = window.target_combo.itemData(i)
                if block is not None and block.name == "Adan, Margie":
                    target_index = i
                    break
            self.assertIsNotNone(target_index)
            window.target_combo.setCurrentIndex(target_index)
            self.assertEqual(window.block.name, "Adan, Margie")
            self.assertGreater(window.changes_table.rowCount(), 0)
            # Default plan fills blanks on ordinary days (8 days x 2 lunch
            # slots) and leaves the RD rows and existing times alone.
            self.assertEqual(len(window.current_updates()), 16)

            # "Use card for all" chooses card values for conflicts too.
            window._use_all_card()
            updates = window.current_updates()
            self.assertEqual(len(updates), 39)
            # Day 8 has no OUT #2 on the card, so it is not cleared.
            self.assertFalse(
                any(u.row == 12 and u.col == 10 for u in updates)
            )

            # Editing a card cell updates the plan.
            item = window.card_table.item(0, 2)
            item.setText("08:01")
            self.assertEqual(window.card.rows[0].slots[0], "08:01")
            self.assertEqual(window.changes[0].card_value, "08:01")

            # Invalid text is rejected and reverted.
            item.setText("not-a-time")
            self.assertEqual(window.card.rows[0].slots[0], "08:01")

            # No save is performed by this smoke test.
            block = find_block(window.index, employee="Adan, Margie")
            self.assertEqual(block.name, "Adan, Margie")
        finally:
            window.close()

    def test_batch_queue_duplicates_and_qwen_choice_are_saved(self) -> None:
        from timecard.gui import QwenReviewDialog, ReviewWindow
        from timecard.sessions import (
            STATUS_DONE,
            STATUS_REVIEWING,
            SessionStore,
        )

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        clean = root / "clean.png"
        messy = root / "messy.png"
        clean_copy = root / "clean-copy.png"
        shutil.copy2(ROOT / "card_clean.png", clean)
        shutil.copy2(ROOT / "card_messy.png", messy)
        shutil.copy2(ROOT / "card_clean.png", clean_copy)

        store = SessionStore(root / "sessions.db")
        self.addCleanup(store.close)
        window = ReviewWindow(store=store)
        try:
            self.assertEqual(store.unique_card_count(window.session.id), 0)
            window._add_photos([str(clean), str(messy), str(clean_copy)])
            # The duplicate copy is skipped and the first card is opened.
            self.assertEqual(store.unique_card_count(window.session.id), 2)
            self.assertEqual(window.queue_list.count(), 2)
            self.assertEqual(window.current_record.source_name, "clean.png")
            self.assertEqual(window.current_record.status, STATUS_REVIEWING)
            self.assertIn("Unique cards in this session: 2", window.unique_label.text())

            # Finishing the first card opens the next waiting card in order.
            window._finish_current_card()
            records = store.list_cards(window.session.id)
            self.assertEqual(records[0].status, STATUS_DONE)
            self.assertEqual(window.current_record.source_name, "messy.png")
            self.assertTrue(window.card.flagged_rows)

            rows = window.card.rows
            row_index = next(i for i, row in enumerate(rows) if row.date == "01/06")
            for index, row in enumerate(rows):
                if row.date == "01/06":
                    row.qwen_slots = ["07:56", "12:01", "12:53", "17:01"]
                elif row.date == "01/07":
                    row.qwen_slots = ["07:56", "12:00", "12:59", "17:01"]
            window._populate_card_table()
            self.assertIn("Qwen", window.card_table.horizontalHeaderItem(6).text())

            # Qwen readings are shown but never applied by default.
            dialog = QwenReviewDialog(window.card, window)
            self.assertEqual(dialog.decisions(), [])
            target = next(
                entry for entry in dialog.entries
                if entry[0] == row_index and entry[1] == 2
            )
            target[2].setCurrentIndex(target[2].findData("qwen"))
            self.assertEqual(dialog.decisions(), [(row_index, 2, "qwen")])
            dialog.close()

            window._apply_qwen_decisions(dialog.decisions())
            self.assertEqual(rows[row_index].slots[2], "12:53")
            persisted = store.get_card(window.current_record.id)
            self.assertEqual(persisted.card.rows[row_index].slots[2], "12:53")
            self.assertEqual(
                persisted.card.rows[row_index].qwen_slots,
                ["07:56", "12:01", "12:53", "17:01"],
            )
        finally:
            window.close()


if __name__ == "__main__":
    unittest.main()
