"""Reads a punch card with Tesseract, keeping each time in its IN/OUT slot.

Usage: python read_card.py card_messy.png [answer_key.json]
"""
import json
import sys

from timecard.card_reader import SLOT_LABELS, compare_with_key, read_card


def main() -> int:
    if len(sys.argv) < 2:
        sys.exit("Usage: python read_card.py card_messy.png [answer_key.json]")
    card = read_card(sys.argv[1])
    print(f"NAME: {card.name or '?'}   NO: {card.number or '?'}")
    for row in card.rows:
        parts = []
        for index, label in enumerate(SLOT_LABELS):
            parts.append(f"{label}={row.slots[index] or '--:--'}")
        flags = ("  <-- " + ", ".join(row.flags)) if row.flags else ""
        print(f"{row.date}  " + "  ".join(parts) + flags)
    for note in card.notes:
        print(f"note: {note}")
    if len(sys.argv) > 2:
        key = json.load(open(sys.argv[2]))
        good, total, dates = compare_with_key(card, key)
        print(
            f"\nMatched {good} of {total} punches, "
            f"{dates} of {len(key)} dates read"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
