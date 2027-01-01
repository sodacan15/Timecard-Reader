"""Launch the Timecard Scanner review window.

Run:  python app.py
"""
import sys
from pathlib import Path

from timecard.gui import launch


def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def main() -> int:
    base = _app_dir()
    card = base / "card_clean.png"
    sample_workbook = base / "11_Payroll Data December 1 - 15, 2026.xlsx"
    return launch(
        card_path=str(card) if card.exists() else None,
        workbook_path=str(sample_workbook) if sample_workbook.exists() else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
