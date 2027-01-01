# Timecard Scanner: Living Document

**Version:** 0.6.0 | **Last updated:** 2026-12-29 (rev 6)
**Maintained by:** both · **Curated by:** Lawrence

---

## Anchor 1: Identity & Context

- **Builder:** Lawrence, planning to vibecode it.
- **User:** his mom, an "Excel person".
- **Scale:** about 100 people's timecards. Pay period not yet known.
- **Cards:** machine-printed, punch-clock style, can be messy.
- **Output:** an Excel file in a custom layout.

---

## Anchor 2: Concept & Living Narrative

### What this is
~~A web app that turns photos of timecards into rows in an Excel file.~~
A local app on her computer that turns photos of timecards into rows in an Excel file.

### Why it exists
So his mom can photograph or scan timecards and encode them into a spreadsheet.

> "simple web app wiith no session permanence"

### Decided
- Local app on her computer with Excel output.
- Tesseract reads the cards; Qwen (via Ollama) checks flagged cards.
  - Use `qwen3-vl:2b-instruct`. The plain `qwen3-vl:2b` tag is thinking-only and
    far too slow on this CPU-only computer.
  - Qwen runs only when the user clicks the re-check button on a flagged card;
    both readings are shown and Qwen is used only when picked.
- Stack: Python, PySide6, OpenCV, openpyxl, SQLite, PyInstaller.
- Built-in sheet editor that opens and saves her local Excel file.
- Batches of 20 pasted pictures, processed one at a time (12-29).
- A built-in checker that reads the Excel file and makes verifying easy.
- Spreadsheets are separated by sessions so information doesn't get muddled.
  Sessions live in SQLite under `%LOCALAPPDATA%\TimecardScanner\`, with copied
  photos in `images\session-<id>\`; duplicates are skipped by image hash.
- Packaged as a windowed onedir PyInstaller app in `dist\TimecardScanner\`
  (Tesseract and Ollama installed separately).

### Proposed (not yet confirmed)
- Checker shows each row beside its card photo (matched by card ID), flagged rows first, and saves fixes to the Excel file.
- Code checks for missing punches, odd time order, unusually long shifts and duplicates.
- Test `qwen3-vl:2b` first, since her computer is lower-spec.
- Where Tesseract and Qwen disagree, show both values and let her pick.
- Automatic backup before every save.
- Photos kept locally until the batch is verified, then deleted.
- Session list shows only the number of unique cards, with no target total.

### Known limits and risks
- Accuracy is untested. Test about 20 real cards, including the worst ones.
- Speed and model size depend on her computer. On this i5-1334U (no usable
  GPU), one Qwen re-check for the 3 flagged rows of `card_messy.png` took about
  88 seconds. Qwen matched the key on `01/06` and `01/07` but invented `17:02`
  for the missing `01/08 OUT #2` punch; default choice keeps Tesseract's blank.
- openpyxl can drop some workbook content, does not calculate formulas and does not open old `.xls` files. Test her real file early.
- The file should be closed in Excel before the app saves it.
- Data lives on one computer, so it needs backups and a retention rule.
- Code checks will not catch a wrong time that still looks normal.

### Open questions
- What are her computer's Windows version, RAM and graphics card?
- How often are cards collected?
- What are the columns and formulas in her real Excel file? (The supplied sample workbook was inspected and mapped: `NAME`/`DATE` 22-row blocks on sheets BD, CD, SD, CSD, BCD; time inputs in E-J; sample cards map E, H, I, J.)
- How does she treat handwritten corrections?
- How long should records be kept?
- Is a session one pay period, or one sitting of encoding?

---

## Anchor 3: Erratum Log

No entries yet.

## Anchor 4: Pivot Log

#### [PIVOT] Tesseract reads first: 2026-12-29
- From: Ollama vision model reads every card
- To: Tesseract reads, Qwen checks flagged cards
- Trigger: Lawrence's suggestion, suited to a lower-spec computer
- Carried forward: local app, batches of 20, sessions, checker, Excel output
- Dropped: AI reading of every card
- Version: 0.3.0 → 0.4.0

#### [PIVOT] Web to local: 2026-12-28
- From: web app with secure storage (Supabase and Vercel proposed)
- To: local app on her computer using Ollama
- Trigger: Lawrence proposed a free AI and a local app
- Carried forward: batches of 20, sessions, review before final output, Excel file
- Dropped: web hosting, online database and login
- Version: 0.2.0 → 0.3.0

#### [PIVOT] Add storage: 2026-12-28
- From: nothing saved
- To: information stored securely
- Trigger: the information needs to persist
- Carried forward: web app, about 20 photos per batch, review before export, Excel output
- Dropped: the no session permanence design
- Version: 0.1.0 → 0.2.0

## Anchor 5: Continuity Handoff

- **Current state:** working sample app (`timecard/` package, `app.py` PySide6 review window, CLI, SQLite sessions, Qwen re-check, 42 tests, README, packaged exe). Tesseract reads cards positionally with deskew: clean card 39/39 punches, messy card flags unclear/missing slots instead of guessing. It matches employee blocks in the sample workbook, shows card vs Excel values, fills only confirmed cells, backs up before saving, and detects an open-in-Excel lock. Local Qwen (`qwen3-vl:2b-instruct`) re-checks flagged rows on request and shows both readings for per-cell choice. Sessions keep separate workbook/photo/readings; up to 20 photos per batch are queued and handled one at a time; each edit/status is saved in SQLite after changes, and saving to Excel marks the card saved. Packaged windowed app built at `dist\TimecardScanner\TimecardScanner.exe` and smoke-tested offscreen with a sample card and workbook. Demo copy in `demo/` applied `card_clean.png` to `Adan, Margie` with the default safe choices (16 lunch fills; existing times and RD rows untouched).
- **What's current:** Anchor 2 and `README.md`.
- **What's dead:** the no session permanence design, the web app design, and the thinking-only `qwen3-vl:2b` model tag (removed).
- **Not built yet:** built-in checker that reads the workbook and verifies rows; real-workbook and real-card confirmation; automatic/session-wide Qwen runs (currently per card, on request).
- **Next step:** try a copy of the real workbook and a few real (messy) cards; confirm real card layout and workbook layout before live payroll use.

## Anchor 6: Denoise Log

| Date | What was pruned | Why |
|------|-----------------|-----|
| — | — | — |

## Anchor 7: Changelog

- **v0.6.0 (2026-12-29):** added local Qwen re-check (`qwen3-vl:2b-instruct`, flagged rows only, side-by-side review choices), SQLite sessions with copied images and 20-photo sequential batch queue, and windowed PyInstaller app at `dist\TimecardScanner\`; 42 tests; updated README and continuity handoff.
- **v0.5.0 (2026-12-29):** built the sample vertical slice (positional reader, workbook mapping/backup/save, review window, CLI, tests, README, demo copy); refined open questions and continuity handoff.
- **v0.4.0 (2026-12-29):** added the third Pivot Log entry.
- **v0.3.0 (2026-12-28):** added the second Pivot Log entry.
- **v0.2.0 (2026-12-28):** added the first Pivot Log entry.
- **v0.1.0 (2026-12-28):** created from Living Document Template v3.
