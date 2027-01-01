"""Compare a read card against a workbook block and build a review plan.

Nothing in this module touches the workbook on disk.  It only compares the
card slots with the values currently in the employee's block and returns a
list of decisions for the review screen or command-line tool.

Defaults are deliberately conservative:

* an empty Excel cell is filled from the card by default;
* a cell that already has a value is kept by default when the card differs,
  so the user has to choose to overwrite it;
* a card slot with no punch never clears an existing Excel value by default.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .card_reader import Card, PunchRow
from .workbook import (
    Block,
    CellUpdate,
    SLOT_COLUMNS,
    SLOT_CARD_LABELS,
    SLOT_LABELS,
    format_excel_value,
    is_time_display,
    parse_time,
)

CHOICE_CARD = "card"
CHOICE_KEEP = "keep"
CHOICE_CLEAR = "clear"


@dataclass
class Change:
    sheet: str
    day: int
    row: int
    slot: int
    col: int
    card_value: Optional[str]
    excel_value: Optional[str]
    default_choice: str
    reason: str
    flags: list[str] = field(default_factory=list)

    @property
    def slot_label(self) -> str:
        return SLOT_LABELS[self.slot]

    @property
    def card_label(self) -> str:
        return SLOT_CARD_LABELS[self.slot]

    @property
    def key(self) -> tuple[int, int]:
        return (self.day, self.slot)

    def needs_decision(self) -> bool:
        return self.excel_value is not None and self.card_value is not None


@dataclass
class UnmatchedRow:
    date: str
    day: Optional[int]
    reason: str


def _slot_flags(row: PunchRow, slot: int) -> list[str]:
    label = SLOT_CARD_LABELS[slot]
    return [flag for flag in row.flags if label in flag]


def build_changes(block: Block, card: Card) -> tuple[list[Change], list[UnmatchedRow]]:
    """Return ``(changes, unmatched_rows)`` for a card and an employee block."""
    changes: list[Change] = []
    unmatched: list[UnmatchedRow] = []

    for row in card.rows:
        if row.day is None:
            unmatched.append(UnmatchedRow(row.date, None, "date could not be read"))
            continue
        if row.day not in block.days:
            unmatched.append(
                UnmatchedRow(
                    row.date,
                    row.day,
                    f"day {row.day} is not in {block.sheet} row block "
                    f"@ {block.display_name}",
                )
            )
            continue

        excel_row = block.days[row.day]
        # If this row uses a non-time code such as RD, A, HD or SHW in any
        # time slot, treat the whole row conservatively: show card values but
        # default to keeping Excel so nobody accidentally mixes a code with
        # half-filled times from the card.
        row_codes = [
            (SLOT_LABELS[slot], block.display(row.day, SLOT_COLUMNS[slot]))
            for slot in range(4)
            if (
                block.display(row.day, SLOT_COLUMNS[slot]) is not None
                and not is_time_display(block.display(row.day, SLOT_COLUMNS[slot]))
            )
        ]
        code_text = ", ".join(f"{label} = {value!r}" for label, value in row_codes)
        for slot in range(4):
            col = SLOT_COLUMNS[slot]
            new = row.slots[slot]
            old = block.display(row.day, col)
            if new is None and old is None:
                continue
            if new is not None and old == new:
                continue

            flags = _slot_flags(row, slot)
            if row_codes:
                default_choice = CHOICE_KEEP
                reason = (
                    f"Excel row has code {code_text}; choose Card or Keep for each cell"
                )
                flags = flags + [f"Excel row has code: {code_text}"]
            elif new is None and old is not None:
                default_choice = CHOICE_KEEP
                reason = "card slot is blank; keep Excel value unless you choose Clear"
            elif old is None and new is not None:
                default_choice = CHOICE_CARD
                reason = "fill blank cell"
            else:
                default_choice = CHOICE_KEEP
                reason = "Excel already has a different value; choose which to use"

            changes.append(
                Change(
                    sheet=block.sheet,
                    day=row.day,
                    row=excel_row,
                    slot=slot,
                    col=col,
                    card_value=new,
                    excel_value=old,
                    default_choice=default_choice,
                    reason=reason,
                    flags=flags,
                )
            )
    return changes, unmatched


def changes_to_updates(
    changes: list[Change],
    choices: Optional[dict[tuple[int, int], str]] = None,
) -> list[CellUpdate]:
    """Turn reviewed changes and per-cell choices into workbook updates."""
    choices = choices or {}
    updates: list[CellUpdate] = []
    for change in changes:
        choice = choices.get(change.key, change.default_choice)
        if choice == CHOICE_KEEP:
            continue
        if choice == CHOICE_CLEAR:
            updates.append(
                CellUpdate(
                    sheet=change.sheet,
                    row=change.row,
                    col=change.col,
                    new_value=None,
                    old_display=change.excel_value,
                )
            )
            continue
        if choice == CHOICE_CARD:
            if change.card_value is None:
                # A blank card slot cannot supply a value; treat as keep.
                continue
            parsed = parse_time(change.card_value)
            if parsed is None:
                raise ValueError(
                    f"Card value {change.card_value!r} for day {change.day} "
                    f"{change.slot_label} is not a valid HH:MM time."
                )
            updates.append(
                CellUpdate(
                    sheet=change.sheet,
                    row=change.row,
                    col=change.col,
                    new_value=parsed,
                    old_display=change.excel_value,
                )
            )
            continue
        raise ValueError(f"Unknown choice {choice!r} for day {change.day}.")
    return updates
