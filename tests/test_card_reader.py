"""Tests for positional card reading with Tesseract."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from timecard.card_reader import SLOT_LABELS, compare_with_key, read_card

ROOT = Path(__file__).resolve().parent.parent
KEY = json.loads((ROOT / "answer_key.json").read_text(encoding="utf-8"))


def _font(size: int) -> ImageFont.ImageFont:
    for name in ("consola.ttf", "DejaVuSansMono.ttf", "cour.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size)


class CardReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.clean = read_card(ROOT / "card_clean.png")
        cls.messy = read_card(ROOT / "card_messy.png")

    def test_clean_card_reads_name_number_and_all_punches(self) -> None:
        card = self.clean
        self.assertEqual(card.name, "JUAN SAMPLE")
        self.assertEqual(card.number, "0042")
        self.assertEqual(len(card.rows), 10)
        self.assertEqual(compare_with_key(card, KEY), (39, 39, 10))

    def test_missing_punch_stays_in_its_own_slot(self) -> None:
        day8 = self.clean.row_for_day(8)
        self.assertIsNotNone(day8)
        # 01/08 only has 3 punches: IN #1, OUT #1, IN #2.  OUT #2 stays blank.
        self.assertEqual(day8.slots, ["07:53", "12:09", "12:50", None])
        self.assertTrue(
            any("missing punch: OUT #2" in flag for flag in day8.flags), day8.flags
        )
        # Every other clean row has all four slots and no flags.
        for row in self.clean.rows:
            if row.day == 8:
                continue
            self.assertTrue(all(row.slots), row)
            self.assertEqual(row.flags, [], row)

    def test_messy_card_flags_unclear_slots_instead_of_guessing(self) -> None:
        card = self.messy
        self.assertEqual(card.name, "JUAN SAMPLE")
        self.assertEqual(card.number, "0042")
        self.assertEqual(len(card.rows), 10)
        matched, total, dates = compare_with_key(card, KEY)
        self.assertEqual(dates, 10)
        self.assertEqual(total, 39)
        # Positional reading recovers more than the old whole-line regex did
        # (36-37 of 39 here) and must never silently misplace a value.
        self.assertGreaterEqual(matched, 36)
        flagged_days = {row.day for row in card.rows if row.flags}
        self.assertTrue({6, 7, 8}.issubset(flagged_days), flagged_days)

        by_date = {row.date: row for row in card.rows}
        for date, expected in KEY.items():
            row = by_date[date]
            for slot_index in range(4):
                got = row.slots[slot_index]
                if got is None:
                    continue
                expected_value = expected[slot_index] if slot_index < len(expected) else None
                if got != expected_value:
                    # Any uncertain/misread value must be flagged, never silent.
                    self.assertTrue(
                        row.flags,
                        f"{date} slot {SLOT_LABELS[slot_index]} = {got}, "
                        f"expected {expected_value}, with no flag",
                    )

    def test_synthetic_blanks_land_in_positional_slots(self) -> None:
        img = Image.new("L", (900, 1000), 245)
        draw = ImageDraw.Draw(img)
        draw.text((60, 40), "TIME CARD (TEST SAMPLE)", font=_font(36), fill=20)
        draw.text((60, 110), "NAME: TEST WORKER    NO: 0007", font=_font(28), fill=20)
        draw.text((60, 160), "DATE     IN     OUT    IN     OUT", font=_font(30), fill=20)

        # Draw times at the same column positions as the sample card so the
        # blanks stay where a missing punch belongs.
        x_positions = (188, 317, 443, 570)
        rows = {
            "01/02": {0: "07:55", 3: "17:00"},            # only IN #1 and OUT #2
            "01/03": {1: "12:01", 2: "12:56"},            # only the middle pair
            "01/04": {0: "07:58", 1: "12:02", 2: "12:57", 3: "17:01"},
        }
        y = 220
        for date, values in rows.items():
            draw.text((60, y), date, font=_font(30), fill=20)
            for slot, value in values.items():
                draw.text((x_positions[slot], y), value, font=_font(30), fill=20)
            y += 65

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "synthetic.png"
            img.save(path)
            card = read_card(path)

        self.assertEqual(card.name, "TEST WORKER")
        self.assertEqual(card.number, "0007")
        by_date = {row.date: row for row in card.rows}
        self.assertEqual(by_date["01/02"].slots, ["07:55", None, None, "17:00"])
        self.assertEqual(by_date["01/03"].slots, [None, "12:01", "12:56", None])
        self.assertEqual(
            by_date["01/04"].slots, ["07:58", "12:02", "12:57", "17:01"]
        )
        self.assertTrue(any("IN #1" in f for f in by_date["01/03"].flags))
        self.assertTrue(any("OUT #2" in f for f in by_date["01/03"].flags))
        self.assertEqual(by_date["01/02"].punches, ["07:55", "17:00"])
        self.assertTrue(any("OUT #1" in f for f in by_date["01/02"].flags))


if __name__ == "__main__":
    unittest.main()
