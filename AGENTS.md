# Timecard Scanner

Local desktop app: photos of machine-printed punch cards become rows in an Excel file.
The user is not a developer. Full context: `docs/timecard-scanner-living-document.md`.

## Stack
Python, PySide6, OpenCV, Tesseract (pytesseract), Ollama `qwen3-vl:2b-instruct`, openpyxl, SQLite, PyInstaller.
Target computer is lower-spec.

## Rules
- Everything runs locally. Never send card images or data to an online service.
- Tesseract reads first. Qwen only re-reads flagged cards.
- Never silently overwrite a value. Show both readings and let the user pick.
- Up to 20 photos per batch, processed one at a time. Save after each card.
- Keep sessions separate. Show only the count of unique cards.
- Back up the Excel file before every save. Explain clearly if it is open in Excel.
- Never guess an unreadable time. Leave it blank and flag it.

## What exists
- `make_card.py`: synthetic test cards and `answer_key.json`.
- `read_card.py`: wrapper printing the positional reader's slots and flags.
- `timecard/`: local package — `card_reader.py` (Tesseract TSV + deskew + positional slots + row boxes), `qwen_check.py` (local Ollama HTTP re-check for flagged rows; never overwrites Tesseract), `sessions.py` (SQLite sessions, copied images, duplicate skip, 20-photo batch queue), `workbook.py` (block discovery, lock check, backup, safe save), `changes.py` (card-vs-Excel review plan), `gui.py` (PySide6 review window with queue/Qwen), `cli.py`.
- `app.py` and `Start Timecard Scanner.bat`: launch the review window.
- `TimecardScanner.spec` and `build_exe.bat`: PyInstaller windowed onedir build.
- `dist/TimecardScanner/TimecardScanner.exe`: packaged windowed app (Tesseract and Ollama installed separately); smoke-tested offscreen with sample card + workbook.
- `tests/`: 42 tests (unittest) covering reader, workbook plan/save/backup/lock, Qwen parsing/errors (mocked), sessions/batch queue, GUI smoke + queue/Qwen choice.
- `demo/`: copy of sample workbook with `card_clean.png` applied to `Adan, Margie` (default safe choices), backup, UI screenshot.
- `README.md`: how to run, use, and rebuild the exe.
- Tesseract 5.4.0 and Ollama on this machine; `qwen3-vl:2b-instruct` pulled. `qwen3-vl:2b` (thinking-only) and derived `qwen3-vl:2b-nothink` were removed. Clean card 39/39, messy card flags the damaged slots instead of guessing. Synthetic data only.

## Run and verify
    pip install -r requirements.txt
    python make_card.py
    python read_card.py card_messy.png answer_key.json
    python -m timecard.cli qwen-status
    python -m timecard.cli read card_messy.png --qwen
    python app.py
    python -m unittest discover -s tests -v

Tesseract and Ollama are installed separately. On this machine
`C:\Users\admin\AppData\Local\Python\bin\python.exe` is the working Python
(plain `python` is a Windows Store stub). Session data lives in
`%LOCALAPPDATA%\TimecardScanner\`; override with `TIMECARD_DATA_DIR` for tests.

## Next tasks, in order
1. DONE for sample: read times by column position; tests in `tests/test_card_reader.py`.
2. DONE for sample: Qwen re-check for flagged cards (`qwen3-vl:2b-instruct` via local Ollama), side-by-side review choices; tests in `tests/test_qwen.py`. Note: Qwen can invent a time for a truly missing punch (seen on `01/08 OUT #2`), so default keep Tesseract and let user pick.
3. DONE for sample: review screen with photo, editable readings, per-cell choices, safe backup/save.
4. DONE for sample: SQLite sessions (separate workbook/images/choices/status), 20-photo sequential batch queue, save after each card, PyInstaller app in `dist/TimecardScanner/`.
5. Next: confirm real workbook and real card layout before live payroll use; built-in workbook checker not built yet.

Sample workbook layout is known (sheets BD/CD/SD/CSD/BCD, 22-row `NAME`/`DATE` blocks, time inputs E-J). Ask before assuming the real workbook or real card layout; real samples have not been provided yet.
