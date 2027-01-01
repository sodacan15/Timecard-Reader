# Timecard Scanner (sample-card version)

This is a working local app built around the sample punch card
(`card_clean.png`, `card_messy.png`) and the sample payroll workbook
(`11_Payroll Data December 1 - 15, 2026.xlsx`).

Everything runs on this computer. No card image or payroll data is sent
anywhere (the Qwen re-check only talks to Ollama on `127.0.0.1`).

## What it does today

1. Reads a card photo locally with Tesseract.
2. Keeps each punch in its printed column: `IN #1`, `OUT #1`, `IN #2`, `OUT #2`.
   A missing punch stays blank in the right place and is flagged instead of
   shifting later times left.
3. Matches the card to an employee block in the workbook (or lets you pick the
   block by hand when the name is not in the workbook, as with `JUAN SAMPLE`).
4. Shows the card photo beside an editable grid, and shows Excel's current
   value next to the card value for every difference.
5. Optionally re-checks **only flagged rows** with local Qwen
   (`qwen3-vl:2b-instruct` through Ollama). Tesseract's reading is kept; Qwen's
   reading is shown beside it and is used only when you pick it.
6. Keeps separate local sessions (SQLite). You can add up to 20 photos at a
   time; cards are read and saved one at a time, duplicates are skipped, and
   each edit/choice/target is saved in the session right away.
7. Saves only the cells you confirm. Before saving it creates a timestamped
   backup in a `backups` folder beside the workbook. If the workbook is open in
   Excel, it stops and tells you to close Excel first.
8. Ships as a windowed desktop app folder (`dist\TimecardScanner\`) built with
   PyInstaller.

## Quick start

### Packaged app (no Python needed on this computer)

Double-click:

```
dist\TimecardScanner\TimecardScanner.exe
```

The packaged app starts with an empty window: use **Open Workbook...** and
**Add Photos (up to 20)...** to begin. Keep the whole `dist\TimecardScanner`
folder together if you copy it to another computer. Tesseract-OCR still needs
to be installed on that computer for card reading; Ollama + Qwen are optional
and only needed for the re-check button.

### From source

Double-click **`Start Timecard Scanner.bat`**.

It opens the review window with `card_clean.png` and the sample workbook
preloaded. Nothing is saved until you click the Save button.

Or, from a command prompt in this folder:

```
C:\Users\admin\AppData\Local\Python\bin\python.exe app.py
```

(On this computer plain `python` points to the Windows Store stub, so the
full path is used. On another computer use whichever `python` has the
packages from `requirements.txt` installed.)

## Using the review window

1. **Session:** the top row shows the current session and the number of
   **unique cards** in it. Use **New Session...** to start a separate one, or
   pick an earlier session from the list. A session remembers its own
   workbook, photos, readings, choices and saved status. Session data lives
   in `%LOCALAPPDATA%\TimecardScanner\sessions.db` with copied photos in
   `%LOCALAPPDATA%\TimecardScanner\images\session-<id>\`.
2. **Open Workbook...** choose the `.xlsx` file for this session.
3. **Add Photos (up to 20)...** choose one or more card photos (PNG, JPG,
   BMP, TIFF, WebP). Up to 20 photos are accepted per batch. A photo already
   in the session (same image bytes) is skipped and not counted again. The
   first new card opens for review; the rest wait in the batch queue.
4. If the card name is found in the workbook, that employee block is selected
   automatically. If not (or if the name appears more than once), pick the
   employee under **Target employee block**.
   The sample card says `JUAN SAMPLE`, which is not in the sample workbook, so
   pick a real block such as `BD row 3 · Adan, Margie` when experimenting.
5. The upper table is what Tesseract read. Double-click a time cell to fix it
   as `HH:MM` (24-hour) or clear it. Flagged rows are highlighted yellow, and
   missing punches are pink.
6. If a row is flagged, you can click **Re-check flagged rows with Qwen** for
   a second local reading. This takes roughly 1–2 minutes on this CPU-only
   computer. Qwen's times appear in the **Qwen re-check** column and in the
   tooltip of each cell. Click **Review Qwen readings...** to see Tesseract,
   Qwen and your current value side by side for every flagged cell and choose
   **Keep current** (default), **Use Qwen**, or **Leave blank**. Qwen never
   changes a value by itself. If Ollama is not running or the model is missing,
   a clear message appears and the Tesseract reading stays usable.
7. The lower table lists every cell where the card and workbook differ.
   Pick **Use card**, **Keep Excel**, or **Clear cell** for each row. Buttons
   apply one choice to all rows.
8. Click **Save N change(s) to Excel...**. Confirm the summary. A backup is
   made first, then the workbook is replaced. Large workbooks take about a
   minute to load and a minute to save with openpyxl; a progress window is
   shown. After saving, the card is marked **Saved to Excel** in the queue and
   the next waiting card opens automatically.
9. **Batch queue buttons:** **Open selected** reopens a queued/saved card;
   **Open next waiting** skips ahead; **Finish card (no save)** marks the
   current card done without writing Excel (it asks first if changes were
   selected).

## Default choices (so nothing is silently overwritten)

- **Blank Excel cell + card time** -> **Use card**.
- **Excel already has a different value** -> **Keep Excel**. You must choose
  **Use card** yourself to overwrite it.
- **Excel row uses a code** such as `RD`, `A`, `HD`, `SHW` -> **Keep Excel**
  for every cell in that row. Change it cell by cell only if the employee
  really worked that day.
- **Card slot is blank** (missing or unclear punch) -> **Keep Excel**; never
  silently clears a value. You can choose **Clear cell** explicitly.
- **Qwen reading differs** -> **Keep current** (Tesseract or your edit). You
  choose Qwen explicitly per cell.

## Qwen re-check: what was tested

- Model: `qwen3-vl:2b-instruct` (1.9 GB). **Do not use `qwen3-vl:2b`**: in
  Ollama that tag is the thinking variant, which spends minutes reasoning on
  this computer and is not usable interactively.
- The check asks Qwen about the flagged rows only, with the whole card image
  so it can see the row positions. On `card_messy.png` the single request for
  the three flagged rows (`01/06`, `01/07`, `01/08`) took about 88 seconds.
- On `01/06` and `01/07` Qwen matched the answer key on every slot, including
  the unclear punches Tesseract flagged.
- On `01/08` Tesseract correctly left `OUT #2` blank (no punch on the card),
  while Qwen invented `17:02`. Always review Qwen's readings; the default
  choice keeps Tesseract's blank, so the invented time is not saved unless you
  pick it.
- Qwen only runs when a card has flagged rows. A clean card never calls
  Ollama.

## Install requirements for Qwen (optional)

1. Install Ollama for Windows and make sure it is running (it listens on
   `http://127.0.0.1:11434`).
2. In a command prompt:

```
ollama pull qwen3-vl:2b-instruct
```

3. Check from this folder:

```
C:\Users\admin\AppData\Local\Python\bin\python.exe -m timecard.cli qwen-status
```

It should print `Local Qwen model ready: qwen3-vl:2b-instruct`. If Ollama is
stopped or the model is missing, the app still works with Tesseract; the
re-check button shows the reason instead of changing anything.

Optional overrides: `TIMECARD_QWEN_MODEL`, `TIMECARD_QWEN_TIMEOUT` (seconds),
`TIMECARD_OLLAMA_URL` (must stay on `127.0.0.1` / `localhost`).

## Where the four card columns go

The sample card has four printed columns. They map to the workbook as:

| Card column | Workbook column | Header |
|---|---|---|
| `IN #1` | E | TIME IN |
| `OUT #1` | H | LUNCH OUT |
| `IN #2` | I | LUNCH IN |
| `OUT #2` | J | TIME OUT |

`BREAK OUT` (F) and `BREAK IN` (G) are left alone because the card has no
break columns and the sample workbook never uses them. The mapping is in
`timecard/workbook.py` (`SLOT_COLUMNS`).

The card date `MM/DD` is matched to the workbook block's day number (for
example `01/06` -> day 6). Only the day of the month is used. The sample
workbook covers days 1-15 of the pay period.

## Files

- `app.py` - opens the review window.
- `Start Timecard Scanner.bat` - double-click launcher from source.
- `dist\TimecardScanner\TimecardScanner.exe` - packaged windowed app.
- `TimecardScanner.spec`, `build_exe.bat` - PyInstaller build files.
- `timecard/card_reader.py` - Tesseract reader with deskew and positional slots.
- `timecard/qwen_check.py` - local Ollama/Qwen re-check for flagged rows.
- `timecard/sessions.py` - SQLite sessions, copied photos and batch queue.
- `timecard/workbook.py` - finds employee blocks, checks for Excel locks,
  creates backups, saves safely.
- `timecard/changes.py` - compares card against Excel and builds the review plan.
- `timecard/gui.py` - PySide6 review window.
- `timecard/cli.py` - command-line tools for reading, previewing and applying.
- `read_card.py` - simple card-reading output using the reader.
- `tests/` - automated tests (42 tests).
- `demo/` - a copy of the sample workbook with `card_clean.png` applied to
  `Adan, Margie` using the default safe choices, its backup, and a UI
  screenshot.

## Command-line examples

```
C:\Users\admin\AppData\Local\Python\bin\python.exe read_card.py card_clean.png answer_key.json

C:\Users\admin\AppData\Local\Python\bin\python.exe -m timecard.cli read card_messy.png --key answer_key.json

C:\Users\admin\AppData\Local\Python\bin\python.exe -m timecard.cli read card_messy.png --qwen --key answer_key.json

C:\Users\admin\AppData\Local\Python\bin\python.exe -m timecard.cli employees "11_Payroll Data December 1 - 15, 2026.xlsx" --contains Adan

C:\Users\admin\AppData\Local\Python\bin\python.exe -m timecard.cli preview card_messy.png "copy of workbook.xlsx" --employee "Adan, Margie" --qwen

C:\Users\admin\AppData\Local\Python\bin\python.exe -m timecard.cli apply card_clean.png "copy of workbook.xlsx" --employee "Adan, Margie"
```

- Add `--prefer-card` to `preview` or `apply` to choose the card value for
  every difference. Without it, conflicts keep Excel's value (but blanks are
  filled, except on code rows such as `RD`).
- Add `--qwen` to re-check flagged rows and show both readings. Add
  `--use-qwen` as well to explicitly adopt Qwen's non-blank readings on
  flagged cells before previewing/applying.

## Rebuild the packaged app

```
C:\Users\admin\AppData\Local\Python\bin\python.exe -m pip install pyinstaller
build_exe.bat
```

or:

```
C:\Users\admin\AppData\Local\Python\bin\python.exe -m PyInstaller --noconfirm --clean TimecardScanner.spec
```

The result is `dist\TimecardScanner\TimecardScanner.exe` (about 270 MB for the
whole folder). Tesseract and Ollama are not bundled.

## Tests

```
C:\Users\admin\AppData\Local\Python\bin\python.exe -m unittest discover -s tests -v
```

42 tests cover the reader, workbook plan/save/backup/lock checks, Qwen parsing
and error handling (mocked; no Ollama needed), sessions/batch queue, and the
GUI (offscreen; never saves the sample workbook).

## Requirements

- Python packages: `pip install -r requirements.txt`
  (Pillow, OpenCV, pytesseract, PySide6-Essentials, openpyxl; pyinstaller only
  needed to rebuild the exe)
- Tesseract-OCR installed separately (found automatically at
  `C:\Program Files\Tesseract-OCR\tesseract.exe`, or set `TESSERACT_CMD`).
- Ollama with `qwen3-vl:2b-instruct` installed separately, optional for the
  Qwen re-check.
- Microsoft Excel is only needed to open the saved workbook; the app uses
  openpyxl and does not require Excel to be running.

## Current limits / not built yet

- Sample-only scope: the workbook layout is coded to the sample's `NAME`/`DATE`
  22-row blocks and the BD/CD/SD/CSD/BCD sheets. Confirm against the real
  workbook and real card layout before using it on live payroll data.
- Qwen on this CPU-only computer takes about 1–2 minutes per flagged card;
  it is a check, not a fast reader.
- A `--use-qwen` or GUI **Use Qwen** choice is still your explicit choice;
  Qwen may invent a time for a truly missing punch (seen on the sample
  `01/08 OUT #2` row).
- openpyxl does not preserve everything Excel can contain; keep the automatic
  backups and check a copy of the real workbook before trusting it.
- Saving a 4 MB workbook takes roughly two minutes (one minute load, one
  minute save) because of the large conditional formatting in the sample file.
- No built-in checker that reads the workbook and verifies rows (planned in
  the living document, not built yet).
