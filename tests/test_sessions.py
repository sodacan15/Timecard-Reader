"""Tests for the local SQLite sessions and small batch queue."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from timecard.card_reader import Card, PunchRow
from timecard.sessions import (
    MAX_BATCH_PHOTOS,
    STATUS_DONE,
    STATUS_QUEUED,
    STATUS_REVIEWING,
    STATUS_SAVED,
    STATUS_SKIPPED,
    SessionStore,
    default_data_dir,
)

ROOT = Path(__file__).resolve().parent.parent


def _card(name: str = "JUAN SAMPLE") -> Card:
    row = PunchRow(
        date="01/01",
        day=1,
        slots=["07:55", "12:02", None, "17:00"],
        flags=["IN #2 unclear"],
        confidence=[90.0, 88.0, 20.0, 91.0],
        qwen_slots=["07:55", "12:02", "12:56", "17:00"],
    )
    return Card(
        path="card_messy.png",
        name=name,
        number="0042",
        rows=[row],
        qwen_model="qwen3-vl:2b-instruct",
        skew=0.25,
        row_boxes=[[40, 220, 690, 275]],
    )


class SessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = SessionStore(self.root / "sessions.db")
        self.addCleanup(self.store.close)
        self.photo_a = self.root / "a.png"
        self.photo_b = self.root / "b.png"
        shutil.copy2(ROOT / "card_clean.png", self.photo_a)
        shutil.copy2(ROOT / "card_messy.png", self.photo_b)

    def test_sessions_are_separate_and_keep_their_own_workbook(self) -> None:
        first = self.store.create_session("Morning")
        second = self.store.create_session("Afternoon")
        self.store.set_session_workbook(first.id, r"C:\payroll\first.xlsx")
        self.store.set_session_workbook(second.id, r"C:\payroll\second.xlsx")
        self.store.import_photos(first.id, [self.photo_a])

        self.assertEqual(self.store.unique_card_count(first.id), 1)
        self.assertEqual(self.store.unique_card_count(second.id), 0)
        self.assertEqual(
            self.store.get_session(first.id).workbook_path, r"C:\payroll\first.xlsx"
        )
        self.assertEqual(
            self.store.get_session(second.id).workbook_path, r"C:\payroll\second.xlsx"
        )
        names = {session.name for session in self.store.list_sessions()}
        self.assertEqual(names, {"Morning", "Afternoon"})

    def test_import_skips_duplicates_within_batch_and_across_calls(self) -> None:
        session = self.store.create_session()
        result = self.store.import_photos(
            session.id, [self.photo_a, self.photo_a, self.photo_b]
        )
        self.assertEqual(len(result.added), 2)
        self.assertEqual(len(result.duplicates), 1)
        self.assertEqual(self.store.unique_card_count(session.id), 2)

        copy = self.root / "a-copy.png"
        shutil.copy2(self.photo_a, copy)
        again = self.store.import_photos(session.id, [copy, self.photo_a])
        self.assertEqual(again.added, [])
        self.assertEqual(len(again.duplicates), 2)
        self.assertEqual(self.store.unique_card_count(session.id), 2)

        existing = self.store.find_card_by_photo(session.id, copy)
        self.assertIsNotNone(existing)
        self.assertEqual(existing.source_name, "a.png")
        # A different session is independent and can hold the same photo.
        other = self.store.create_session()
        self.assertEqual(len(self.store.import_photos(other.id, [self.photo_a]).added), 1)

    def test_import_rejects_more_than_batch_limit(self) -> None:
        session = self.store.create_session()
        photos = []
        for index in range(MAX_BATCH_PHOTOS + 1):
            path = self.root / f"p{index}.png"
            path.write_bytes(f"fake image {index}".encode())
            photos.append(path)
        with self.assertRaises(ValueError):
            self.store.import_photos(session.id, photos)
        self.assertEqual(self.store.unique_card_count(session.id), 0)
        self.assertEqual(len(self.store.import_photos(session.id, photos[:20]).added), 20)

    def test_card_state_roundtrip_keeps_qwen_readings(self) -> None:
        session = self.store.create_session()
        record = self.store.import_photos(session.id, [self.photo_b]).added[0]
        self.assertEqual(record.status, STATUS_QUEUED)

        card = _card()
        saved = self.store.save_card_state(
            record.id,
            card,
            choices={(1, 2): "card"},
            target_sheet="BD",
            target_name_row=3,
            status=STATUS_REVIEWING,
        )
        assert saved is not None
        self.assertEqual(saved.name, "JUAN SAMPLE")
        self.assertEqual(saved.number, "0042")
        self.assertEqual(saved.status, STATUS_REVIEWING)
        self.assertEqual(saved.target_sheet, "BD")
        self.assertEqual(saved.target_name_row, 3)
        self.assertEqual(saved.choices, {(1, 2): "card"})
        self.assertEqual(saved.card.rows[0].tesseract_slots, ["07:55", "12:02", None, "17:00"])
        self.assertEqual(
            saved.card.rows[0].qwen_slots, ["07:55", "12:02", "12:56", "17:00"]
        )
        self.assertEqual(saved.card.qwen_model, "qwen3-vl:2b-instruct")
        self.assertEqual(saved.card.row_boxes, [[40, 220, 690, 275]])
        self.assertAlmostEqual(saved.card.skew, 0.25)
        # The copied photo lives inside the session folder, not the original.
        self.assertTrue(Path(saved.image_path).exists())
        self.assertEqual(Path(saved.image_path).parent.name, f"session-{session.id}")
        self.assertNotEqual(Path(saved.image_path), self.photo_b)

        # A second save without choices keeps the previously chosen decisions.
        saved2 = self.store.save_card_state(record.id, card)
        self.assertEqual(saved2.choices, {(1, 2): "card"})

    def test_queue_order_resume_and_statuses(self) -> None:
        session = self.store.create_session()
        records = self.store.import_photos(session.id, [self.photo_a, self.photo_b]).added
        first, second = records

        nxt = self.store.next_pending_card(session.id)
        self.assertEqual(nxt.id, first.id)
        started = self.store.start_card(first.id)
        self.assertEqual(started.status, STATUS_REVIEWING)
        # The card being reviewed stays first so a reload resumes it.
        self.assertEqual(self.store.next_pending_card(session.id).id, first.id)
        self.assertEqual(
            self.store.next_pending_card(session.id, exclude_id=first.id).id, second.id
        )
        self.assertEqual(self.store.pending_count(session.id), 2)

        saved = self.store.mark_saved(first.id, backup_path=r"C:\backups\one.xlsx")
        self.assertEqual(saved.status, STATUS_SAVED)
        self.assertEqual(saved.backup_path, r"C:\backups\one.xlsx")
        self.assertIsNotNone(saved.saved_at)
        self.assertEqual(self.store.next_pending_card(session.id).id, second.id)

        self.assertEqual(self.store.mark_done(second.id).status, STATUS_DONE)
        self.assertIsNone(self.store.next_pending_card(session.id))
        self.assertEqual(self.store.pending_count(session.id), 0)
        self.assertEqual(self.store.skip_card(second.id).status, STATUS_SKIPPED)

    def test_delete_session_removes_only_its_own_images(self) -> None:
        keep = self.store.create_session("Keep")
        drop = self.store.create_session("Drop")
        kept = self.store.import_photos(keep.id, [self.photo_a]).added[0]
        dropped = self.store.import_photos(drop.id, [self.photo_a]).added[0]
        self.store.delete_session(drop.id)
        self.assertIsNone(self.store.get_session(drop.id))
        self.assertFalse(Path(dropped.image_path).parent.exists())
        self.assertTrue(Path(kept.image_path).exists())
        self.assertIsNotNone(self.store.get_session(keep.id))

    def test_default_data_dir_uses_override(self) -> None:
        old = os.environ.get("TIMECARD_DATA_DIR")
        os.environ["TIMECARD_DATA_DIR"] = str(self.root / "custom")
        try:
            self.assertEqual(default_data_dir(), self.root / "custom")
        finally:
            if old is None:
                os.environ.pop("TIMECARD_DATA_DIR", None)
            else:
                os.environ["TIMECARD_DATA_DIR"] = old


if __name__ == "__main__":
    unittest.main()
