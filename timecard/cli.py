"""Command-line entry points for the sample-card timecard system.

Usage examples:

    python -m timecard.cli read card_clean.png --key answer_key.json
    python -m timecard.cli employees "11_Payroll Data December 1 - 15, 2026.xlsx"
    python -m timecard.cli preview card_clean.png "[workbook].xlsx" --employee "Adan, Margie"
    python -m timecard.cli apply card_clean.png "[workbook].xlsx" --employee "Adan, Margie" --prefer-card
    python -m timecard.cli read card_messy.png --qwen
    python -m timecard.cli qwen-status
    python -m timecard.cli gui
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .card_reader import Card, compare_with_key, read_card
from .changes import (
    CHOICE_CARD,
    CHOICE_KEEP,
    Change,
    build_changes,
    changes_to_updates,
)
from .workbook import (
    Block,
    SLOT_CARD_LABELS,
    SLOT_LABELS,
    TimecardIndex,
    WorkbookChangedError,
    WorkbookOpenError,
    find_block,
    index_workbook,
    save_updates,
)


def _print_card(card: Card) -> None:
    print(f"Card: {card.path}")
    print(f"Name: {card.name or '(not read)'}    No: {card.number or '(not read)'}")
    for note in card.notes:
        print(f"  note: {note}")
    if card.qwen_error:
        print(f"  Qwen re-check did not run: {card.qwen_error}")
    elif card.qwen_model:
        print(f"  Qwen re-check model: {card.qwen_model}")
    print()
    for row in card.rows:
        cells = []
        for index in range(4):
            value = row.slots[index] or "--:--"
            cells.append(f"{SLOT_CARD_LABELS[index]} {value}")
        flags = ("   <-- " + ", ".join(row.flags)) if row.flags else ""
        print(f"{row.date}   " + "   ".join(cells) + flags)
        if row.qwen_slots is not None:
            qcells = []
            for index in range(4):
                value = row.qwen_slots[index] or "--:--"
                qcells.append(f"{SLOT_CARD_LABELS[index]} {value}")
            note = f"  ({row.qwen_note})" if row.qwen_note else ""
            print(f"         Qwen: " + "   ".join(qcells) + note)
    print()


def _run_qwen_if_asked(card: Card, args: argparse.Namespace) -> None:
    if not (getattr(args, "qwen", False) or getattr(args, "use_qwen", False)):
        return
    from .qwen_check import recheck_card, use_qwen_readings

    def progress(message: str) -> None:
        print(f"  {message}", file=sys.stderr, flush=True)

    recheck_card(card, progress=progress)
    if getattr(args, "use_qwen", False) and not card.qwen_error:
        changed = use_qwen_readings(card)
        print(
            f"Applied Qwen readings to {changed} flagged cell(s) as requested.",
            file=sys.stderr,
        )


def _resolve_block(index: TimecardIndex, card: Card, args: argparse.Namespace) -> Block:
    employee = getattr(args, "employee", None)
    sheet = getattr(args, "sheet", None)
    if employee:
        matches = index.find(employee)
        if sheet:
            matches = [b for b in matches if b.sheet == sheet]
        if not matches:
            suggestions = index.fuzzy(employee)
            if suggestions:
                hint = "; ".join(
                    f"{b.sheet}: {b.display_name}" for _score, b in suggestions
                )
                raise LookupError(
                    f"No employee named {employee!r}. Closest matches: {hint}"
                )
            raise LookupError(f"No employee named {employee!r} in the workbook.")
        if len(matches) > 1:
            options = "; ".join(
                f"{b.sheet} row {b.name_row}: {b.display_name}" for b in matches
            )
            raise LookupError(
                f"{employee!r} appears more than once. Use --sheet to pick: {options}"
            )
        return matches[0]

    # No explicit target: try the name printed on the card.
    matches = index.find(card.name)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        options = "; ".join(
            f"{b.sheet} row {b.name_row}: {b.display_name}" for b in matches
        )
        raise LookupError(
            f"Card name {card.name!r} appears more than once: {options}. "
            "Pass --employee and --sheet to choose."
        )
    suggestions = index.fuzzy(card.name)
    hint = ""
    if suggestions:
        hint = " Closest: " + "; ".join(
            f"{b.sheet}: {b.display_name}" for _score, b in suggestions
        )
    raise LookupError(
        f"Card name {card.name!r} was not found in the workbook.{hint} "
        "Pass --employee \"Name as in workbook\" to choose the target block."
    )


def cmd_read(args: argparse.Namespace) -> int:
    card = read_card(args.card)
    _run_qwen_if_asked(card, args)
    if args.json:
        print(json.dumps(card.as_dict(), indent=2))
    else:
        _print_card(card)
    if args.key:
        key = json.loads(Path(args.key).read_text(encoding="utf-8"))
        good, total, dates = compare_with_key(card, key)
        print(
            f"Matched {good} of {total} punches, "
            f"{dates} of {len(key)} dates read"
        )
    return 0


def cmd_employees(args: argparse.Namespace) -> int:
    index = index_workbook(args.workbook)
    needle = (args.contains or "").casefold()
    count = 0
    for block in index.blocks:
        if needle and needle not in (block.name or "").casefold() and needle not in block.sheet.casefold():
            continue
        schedule = f"  [{block.schedule}]" if block.schedule else ""
        print(
            f"{block.sheet:<4} row {block.name_row:<5} {block.display_name}{schedule}"
        )
        count += 1
    print(f"\n{count} block(s), {len(index.blocks)} total across sheets {', '.join(index.sheets())}")
    return 0


def _choose_all_card(changes: list[Change]) -> dict[tuple[int, int], str]:
    choices: dict[tuple[int, int], str] = {}
    for change in changes:
        if change.card_value is not None:
            choices[change.key] = CHOICE_CARD
    return choices


def _describe_change(change: Change) -> str:
    old = change.excel_value if change.excel_value is not None else "(blank)"
    new = change.card_value if change.card_value is not None else "(no punch)"
    return f"{old} -> {new}"


def cmd_preview(args: argparse.Namespace) -> int:
    card = read_card(args.card)
    _run_qwen_if_asked(card, args)
    index = index_workbook(args.workbook)
    block = _resolve_block(index, card, args)
    changes, unmatched = build_changes(block, card)
    choices = _choose_all_card(changes) if args.prefer_card else {}

    _print_card(card)
    print(
        f"Target: {block.sheet} row {block.name_row}  {block.display_name}"
        + (f"  [{block.schedule}]" if block.schedule else "")
    )
    print()
    if not changes:
        print("No differences to report.")
    else:
        print(f"{'Day':>3}  {'Slot':<10} {'Excel now':<11} {'Card':<9} Choice / reason")
        print("-" * 78)
        for change in changes:
            choice = choices.get(change.key, change.default_choice)
            old = change.excel_value if change.excel_value is not None else "(blank)"
            new = change.card_value if change.card_value is not None else "(blank)"
            status = choice
            print(
                f"{change.day:>3}  {change.slot_label:<10} {old:<11} {new:<9} "
                f"{status:<7} {change.reason}"
            )
            for flag in change.flags:
                print(f"      ! {flag}")
    if unmatched:
        print("\nCard rows not matched to this block:")
        for row in unmatched:
            print(f"  {row.date}: {row.reason}")

    updates = changes_to_updates(changes, choices)
    overwrites = sum(
        1
        for update in updates
        if update.old_display is not None
    )
    fills = len(updates) - overwrites
    print(
        f"\nWould change {len(updates)} cell(s): {fills} fill(s), "
        f"{overwrites} overwrite(s)."
    )
    if not args.prefer_card and any(c.needs_decision() for c in changes):
        print(
            "Cells where Excel already has a value default to 'keep'. "
            "Use --prefer-card to choose the card values, or use the GUI to pick per cell."
        )
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    card = read_card(args.card)
    _run_qwen_if_asked(card, args)
    index = index_workbook(args.workbook)
    block = _resolve_block(index, card, args)
    changes, _unmatched = build_changes(block, card)
    choices = _choose_all_card(changes) if args.prefer_card else {}
    updates = changes_to_updates(changes, choices)

    if not updates:
        print("Nothing to save: every decision is Keep or there are no differences.")
        return 0

    print(
        f"Applying {len(updates)} cell change(s) to {block.sheet} "
        f"{block.display_name} in {args.workbook}"
    )
    try:
        result = save_updates(args.workbook, updates, progress=lambda msg: print(f"  {msg}", flush=True))
    except (WorkbookOpenError, WorkbookChangedError, PermissionError, FileNotFoundError) as exc:
        print(f"\nNot saved: {exc}", file=sys.stderr)
        return 1
    print(f"Saved {result.changed} cell(s).")
    if result.backup_path:
        print(f"Backup: {result.backup_path}")
    return 0


def cmd_qwen_status(_args: argparse.Namespace) -> int:
    from .qwen_check import qwen_status

    ok, message = qwen_status()
    print(message)
    return 0 if ok else 1


def cmd_gui(args: argparse.Namespace) -> int:
    from .gui import launch

    return launch(
        card_path=args.card,
        workbook_path=args.workbook,
        employee=args.employee,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m timecard.cli",
        description="Read sample punch cards and update the payroll workbook locally.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_read = sub.add_parser("read", help="Read a card and show slots and flags.")
    p_read.add_argument("card", help="Card image (PNG/JPG)")
    p_read.add_argument("--key", help="Optional answer_key.json to score against")
    p_read.add_argument("--json", action="store_true", help="Print JSON")
    p_read.add_argument(
        "--qwen",
        action="store_true",
        help="Re-check flagged rows with local Qwen and show both readings",
    )
    p_read.add_argument(
        "--use-qwen",
        action="store_true",
        help="With Qwen: adopt Qwen's non-blank readings on flagged cells",
    )
    p_read.set_defaults(func=cmd_read)

    p_emp = sub.add_parser("employees", help="List employee blocks in the workbook.")
    p_emp.add_argument("workbook", help="Excel workbook (.xlsx)")
    p_emp.add_argument("--contains", help="Filter by name or sheet")
    p_emp.set_defaults(func=cmd_employees)

    p_prev = sub.add_parser("preview", help="Preview changes without saving.")
    p_prev.add_argument("card")
    p_prev.add_argument("workbook")
    p_prev.add_argument("--employee", help="Employee name as printed in the workbook")
    p_prev.add_argument("--sheet", help="Timecard sheet (BD, CD, SD, CSD, BCD)")
    p_prev.add_argument(
        "--prefer-card",
        action="store_true",
        help="Choose card values for conflicts too (default keeps existing Excel values)",
    )
    p_prev.add_argument(
        "--qwen",
        action="store_true",
        help="Re-check flagged rows with local Qwen and show both readings",
    )
    p_prev.add_argument(
        "--use-qwen",
        action="store_true",
        help="With Qwen: adopt Qwen's non-blank readings on flagged cells",
    )
    p_prev.set_defaults(func=cmd_preview)

    p_apply = sub.add_parser("apply", help="Save changes to the workbook (with backup).")
    p_apply.add_argument("card")
    p_apply.add_argument("workbook")
    p_apply.add_argument("--employee")
    p_apply.add_argument("--sheet")
    p_apply.add_argument(
        "--prefer-card",
        action="store_true",
        help="Overwrite conflicting Excel times with card values",
    )
    p_apply.add_argument(
        "--qwen",
        action="store_true",
        help="Re-check flagged rows with local Qwen before applying",
    )
    p_apply.add_argument(
        "--use-qwen",
        action="store_true",
        help="With Qwen: adopt Qwen's non-blank readings on flagged cells",
    )
    p_apply.set_defaults(func=cmd_apply)

    p_qwen = sub.add_parser(
        "qwen-status", help="Check whether local Ollama and the Qwen model are ready."
    )
    p_qwen.set_defaults(func=cmd_qwen_status)

    p_gui = sub.add_parser("gui", help="Open the review window.")
    p_gui.add_argument("--card", default=None)
    p_gui.add_argument("--workbook", default=None)
    p_gui.add_argument("--employee", default=None)
    p_gui.set_defaults(func=cmd_gui)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (LookupError, ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
