"""Work with the timecard blocks in the payroll workbook.

The workbook used for testing stores each employee's daily punches in a
22-row block on a timecard sheet (BD, CD, SD, CSD, BCD).  Each block looks
like this:

    row s     NAME in D, employee name in E, schedule in K
    row s+1   DATE | TIME IN | BREAK OUT | BREAK IN | LUNCH OUT | LUNCH IN | TIME OUT | ...
    row s+2   day 1  ... input cells are E:J
    ...
    row s+17  day 15 / spare
    row s+18  TOTAL row with formulas

Only E:J (and the remark code in N) are inputs.  Everything else is formulas
and formatting that must be left alone.

Card slots map to workbook input columns as follows (the four punches on the
sample card are IN, OUT, IN, OUT):

    slot 0  IN #1   -> E  TIME IN
    slot 1  OUT #1  -> H  LUNCH OUT
    slot 2  IN #2   -> I  LUNCH IN
    slot 3  OUT #2  -> J  TIME OUT

BREAK OUT (F) and BREAK IN (G) are left untouched because the card has no
break columns and the existing workbook data never fills those two columns.
"""

from __future__ import annotations

import datetime as dt
import difflib
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import openpyxl

# Card slot (0..3) -> worksheet column number.
SLOT_COLUMNS: tuple[int, int, int, int] = (5, 8, 9, 10)  # E, H, I, J
SLOT_LABELS = ("TIME IN", "LUNCH OUT", "LUNCH IN", "TIME OUT")
SLOT_CARD_LABELS = ("IN #1", "OUT #1", "IN #2", "OUT #2")
CODE_COLUMN = 14  # N: remark codes such as RD, A, HD, SHW
DATA_ROW_COUNT = 16
INPUT_COLUMNS = (5, 6, 7, 8, 9, 10, CODE_COLUMN)


class WorkbookOpenError(RuntimeError):
    """Raised when the workbook cannot be written because Excel has it open."""


class WorkbookChangedError(RuntimeError):
    """Raised when the workbook differs from what the user reviewed."""


@dataclass
class Block:
    sheet: str
    name_row: int
    name: Optional[str]
    schedule: Optional[str] = None
    rest_day: Optional[str] = None
    days: dict[int, int] = field(default_factory=dict)  # day number -> Excel row
    values: dict[int, dict[int, Any]] = field(default_factory=dict)  # day -> {col: raw}

    @property
    def display_name(self) -> str:
        return self.name or "(unnamed block)"

    def raw(self, day: int, col: int) -> Any:
        return self.values.get(day, {}).get(col)

    def display(self, day: int, col: int) -> Optional[str]:
        return format_excel_value(self.raw(day, col))


@dataclass
class TimecardIndex:
    path: str
    blocks: list[Block] = field(default_factory=list)

    def find(self, name: Optional[str]) -> list[Block]:
        key = normalize_name(name)
        if not key:
            return []
        return [b for b in self.blocks if normalize_name(b.name) == key]

    def fuzzy(self, name: Optional[str], limit: int = 5) -> list[tuple[float, Block]]:
        key = normalize_name(name)
        if not key:
            return []
        scored: list[tuple[float, Block]] = []
        for block in self.blocks:
            candidate = normalize_name(block.name)
            if not candidate:
                continue
            ratio = difflib.SequenceMatcher(None, key, candidate).ratio()
            if ratio >= 0.72:
                scored.append((ratio, block))
        scored.sort(key=lambda item: (-item[0], item[1].sheet, item[1].name_row))
        return scored[:limit]

    def sheets(self) -> list[str]:
        seen: list[str] = []
        for block in self.blocks:
            if block.sheet not in seen:
                seen.append(block.sheet)
        return seen


@dataclass
class CellUpdate:
    sheet: str
    row: int
    col: int
    new_value: Optional[dt.time]  # None clears the cell
    old_display: Optional[str] = ""
    check_old: bool = True


@dataclass
class SaveResult:
    backup_path: Optional[Path]
    changed: int


def normalize_name(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("\u00a0", " ")
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return text


def format_excel_value(raw: Any) -> Optional[str]:
    """Display any workbook cell value as text, using HH:MM for times."""
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        return raw.strftime("%H:%M")
    if isinstance(raw, dt.time):
        return raw.strftime("%H:%M")
    if isinstance(raw, bool):
        return str(raw)
    if isinstance(raw, (int, float)):
        if 0 < float(raw) < 1:
            total_minutes = int(round(float(raw) * 24 * 60))
            hours, minutes = divmod(total_minutes, 60)
            return f"{hours:02d}:{minutes:02d}"
        return str(raw)
    text = str(raw).strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", text)
    if m and 0 <= int(m.group(1)) <= 23 and 0 <= int(m.group(2)) <= 59:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return text


def parse_time(text: str) -> Optional[dt.time]:
    """Parse a strict ``HH:MM`` or ``H:MM`` string into a time, else None."""
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (text or "").strip())
    if not m:
        return None
    return dt.time(int(m.group(1)), int(m.group(2)))


def is_time_display(value: Optional[str]) -> bool:
    return bool(value and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value))


def _block_starts(rows: list[tuple]) -> list[int]:
    """Return 1-based Excel rows where a NAME/DATE block starts."""
    starts: list[int] = []
    for idx in range(len(rows) - 1):
        d_here = rows[idx][3] if len(rows[idx]) > 3 else None
        d_next = rows[idx + 1][3] if len(rows[idx + 1]) > 3 else None
        if (
            isinstance(d_here, str)
            and d_here.strip().upper() == "NAME"
            and isinstance(d_next, str)
            and d_next.strip().upper() == "DATE"
        ):
            starts.append(idx + 1)
    return starts


def _first_block_days(rows: list[tuple], start_row: int) -> list[int]:
    """Read the day numbers from the first block of a sheet."""
    days: list[int] = []
    for offset in range(DATA_ROW_COUNT):
        idx = start_row - 1 + 2 + offset
        if idx >= len(rows):
            days.append(0)
            continue
        value = rows[idx][3] if len(rows[idx]) > 3 else None
        day = 0
        if isinstance(value, bool):
            day = 0
        elif isinstance(value, (int, float)):
            day = int(round(float(value)))
        elif isinstance(value, str):
            try:
                day = int(float(value.strip()))
            except ValueError:
                day = 0
        days.append(day)
    return days


def index_workbook(path: str | os.PathLike) -> TimecardIndex:
    """Read the timecard blocks from a workbook using fast read-only mode."""
    path_str = str(path)
    if not Path(path_str).exists():
        raise FileNotFoundError(f"Workbook not found: {path_str}")
    wb = openpyxl.load_workbook(path_str, read_only=True, data_only=False)
    blocks: list[Block] = []
    try:
        for ws in wb.worksheets:
            # Only timecard sheets contain NAME/DATE blocks.  Peek at the top
            # of each sheet first: some sheets in the payroll file have a
            # million formatted rows and are very slow to stream in full.
            preview_rows = list(
                ws.iter_rows(
                    min_row=1, max_row=200, min_col=1, max_col=15, values_only=True
                )
            )
            if not _block_starts(preview_rows):
                continue
            rows = list(
                ws.iter_rows(min_col=1, max_col=15, values_only=True)
            )
            starts = _block_starts(rows)
            if not starts:
                continue
            day_numbers = _first_block_days(rows, starts[0])
            if not any(day > 0 for day in day_numbers):
                day_numbers = list(range(1, DATA_ROW_COUNT)) + [0]
            for start_row in starts:
                idx = start_row - 1
                name_raw = rows[idx][4] if len(rows[idx]) > 4 else None
                name = (
                    str(name_raw).strip()
                    if name_raw is not None and str(name_raw).strip()
                    else None
                )
                schedule_raw = rows[idx][10] if len(rows[idx]) > 10 else None
                schedule = (
                    str(schedule_raw).strip()
                    if schedule_raw is not None and str(schedule_raw).strip()
                    else None
                )
                rest_raw = rows[idx][8] if len(rows[idx]) > 8 else None
                rest_day = (
                    str(rest_raw).strip()
                    if rest_raw is not None and str(rest_raw).strip()
                    else None
                )
                block = Block(
                    sheet=ws.title,
                    name_row=start_row,
                    name=name,
                    schedule=schedule,
                    rest_day=rest_day,
                )
                for offset, day in enumerate(day_numbers):
                    if day <= 0:
                        continue
                    excel_row = start_row + 2 + offset
                    data_idx = excel_row - 1
                    if data_idx >= len(rows):
                        continue
                    row_values = rows[data_idx]
                    block.days[day] = excel_row
                    values: dict[int, Any] = {}
                    for col in INPUT_COLUMNS:
                        if col - 1 < len(row_values):
                            raw = row_values[col - 1]
                            if raw is not None:
                                values[col] = raw
                    block.values[day] = values
                blocks.append(block)
    finally:
        wb.close()
    return TimecardIndex(path=path_str, blocks=blocks)


def find_block(
    index: TimecardIndex,
    *,
    employee: Optional[str] = None,
    sheet: Optional[str] = None,
    name_row: Optional[int] = None,
) -> Block:
    """Resolve one block by exact employee name / sheet / block row."""
    matches = list(index.blocks)
    if employee is not None:
        matches = [b for b in matches if normalize_name(b.name) == normalize_name(employee)]
    if sheet is not None:
        matches = [b for b in matches if b.sheet == sheet]
    if name_row is not None:
        matches = [b for b in matches if b.name_row == name_row]

    if not matches:
        suggestions = index.fuzzy(employee) if employee else []
        if suggestions:
            hint = ", ".join(
                f"{b.sheet}: {b.display_name}" for _score, b in suggestions
            )
            raise LookupError(
                f"No exact match for employee {employee!r}. Closest: {hint}"
            )
        raise LookupError(f"No matching employee block found for {employee!r}.")

    if len(matches) > 1:
        if employee is None and sheet is not None and len(matches) == 1:
            return matches[0]
        # If employee and sheet are both given but duplicate blocks exist in
        # that sheet, prefer the first one rather than failing needlessly.
        if employee is not None and sheet is not None and len(matches) > 1:
            return matches[0]
        options = ", ".join(
            f"{b.sheet} row {b.name_row}: {b.display_name}" for b in matches
        )
        raise LookupError(
            f"More than one employee block matches. Use --sheet to choose one: {options}"
        )
    return matches[0]


def _backup_path(path: Path) -> Path:
    backups_dir = path.parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = backups_dir / f"{path.stem}.backup-{stamp}{path.suffix}"
    counter = 1
    while candidate.exists():
        candidate = backups_dir / f"{path.stem}.backup-{stamp}-{counter}{path.suffix}"
        counter += 1
    return candidate


def ensure_workbook_closed(path: str | os.PathLike) -> None:
    """Raise a clear error when the workbook is locked or open in Excel."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Workbook not found: {p}")
    lock_file = p.with_name("~$" + p.name)
    if lock_file.exists():
        raise WorkbookOpenError(
            "The workbook appears to be open in Excel. Close Excel and try again."
        )
    try:
        with open(p, "r+b"):
            pass
    except PermissionError as exc:
        raise WorkbookOpenError(
            "The workbook is open or locked by another program (probably Excel). "
            "Close it and try again."
        ) from exc


def save_updates(
    path: str | os.PathLike,
    updates: list[CellUpdate],
    progress: Optional[Callable[[str], None]] = None,
) -> SaveResult:
    """Apply reviewed cell updates to the workbook, with backup and checks.

    The workbook is loaded fresh, every update is checked against the value
    the reviewer saw, a timestamped backup is created, and the new file is
    written to a temporary name before replacing the original.  If anything
    fails before that final replace, the original file is untouched.
    """
    path = Path(path)
    if not updates:
        return SaveResult(backup_path=None, changed=0)

    def report(message: str) -> None:
        if progress:
            progress(message)

    ensure_workbook_closed(path)

    report("Loading workbook (this can take a minute on a large file)…")
    wb = openpyxl.load_workbook(path, data_only=False)

    # Check that nothing changed since the reviewer looked at the values.
    for update in updates:
        if update.sheet not in wb.sheetnames:
            raise WorkbookChangedError(f"Sheet {update.sheet!r} no longer exists.")
        cell = wb[update.sheet].cell(row=update.row, column=update.col)
        current = format_excel_value(cell.value)
        if update.check_old and current != update.old_display:
            coord = cell.coordinate
            raise WorkbookChangedError(
                f"{update.sheet}!{coord} changed since it was reviewed "
                f"(expected {update.old_display!r}, found {current!r}). "
                "Reload the workbook and review again."
            )

    # Apply the chosen values.
    for update in updates:
        cell = wb[update.sheet].cell(row=update.row, column=update.col)
        cell.value = update.new_value  # datetime.time or None

    if wb.calculation is None:
        wb.calculation = openpyxl.workbook.properties.CalcProperties()
    wb.calculation.fullCalcOnLoad = True

    report("Creating backup…")
    backup = _backup_path(path)
    shutil.copy2(path, backup)

    tmp_path = path.with_name(f".{path.stem}.saving-{os.getpid()}{path.suffix}")
    try:
        report("Saving workbook…")
        wb.save(tmp_path)
        report("Finishing save…")
        os.replace(tmp_path, path)
    except PermissionError as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise WorkbookOpenError(
            "Could not replace the workbook because it is open in Excel. "
            "Close Excel and try again. The original file and the backup were not changed."
        ) from exc
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return SaveResult(backup_path=backup, changed=len(updates))
