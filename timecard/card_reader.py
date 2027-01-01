"""Read a punch card image locally with Tesseract.

Times are assigned to the four printed columns (IN, OUT, IN, OUT) by their
horizontal position.  A missing or unreadable punch is therefore left in the
correct slot and flagged instead of shifting later times into the wrong slot.

The four card slots are named:

    slot 0  IN #1   -> workbook TIME IN
    slot 1  OUT #1  -> workbook LUNCH OUT
    slot 2  IN #2   -> workbook LUNCH IN
    slot 3  OUT #2  -> workbook TIME OUT

The slot-to-workbook mapping lives in ``timecard.workbook``.
"""

from __future__ import annotations

import math
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
import pytesseract

SLOT_LABELS = ("IN #1", "OUT #1", "IN #2", "OUT #2")
SLOT_COUNT = 4

TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)")
STRICT_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})$")

# A time read with confidence below this is kept but flagged for review.
TIME_LOW_CONF = 60.0
# A date read with confidence below this is flagged for review.
DATE_LOW_CONF = 45.0
# Minimum confidence for a token to be used when locating the printed columns.
COLUMN_CONF = 35.0


@dataclass
class Word:
    text: str
    conf: float
    left: int
    top: int
    width: int
    height: int
    line: tuple[int, int, int]

    @property
    def cx(self) -> float:
        return self.left + self.width / 2.0

    @property
    def cy(self) -> float:
        return self.top + self.height / 2.0

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


@dataclass
class PunchRow:
    """One printed date line on the card.

    ``slots`` is the working reading used for workbook updates.  It starts as
    the Tesseract reading.  ``tesseract_slots`` keeps the original OCR reading
    and ``qwen_slots`` keeps the independent Qwen re-check, so the review
    screen can always show both and let the user pick.
    """

    date: str
    day: Optional[int]
    slots: list[Optional[str]]
    flags: list[str] = field(default_factory=list)
    confidence: list[Optional[float]] = field(default_factory=list)
    tesseract_slots: Optional[list[Optional[str]]] = None
    qwen_slots: Optional[list[Optional[str]]] = None
    qwen_note: Optional[str] = None

    def __post_init__(self) -> None:
        if self.tesseract_slots is None:
            self.tesseract_slots = list(self.slots)

    @property
    def punches(self) -> list[str]:
        """Recognised times in slot order (blanks omitted), for older callers."""
        return [s for s in self.slots if s]

    def as_dict(self) -> dict:
        return {
            "date": self.date,
            "day": self.day,
            "slots": list(self.slots),
            "flags": list(self.flags),
            "confidence": list(self.confidence),
            "tesseract_slots": list(self.tesseract_slots or self.slots),
            "qwen_slots": None if self.qwen_slots is None else list(self.qwen_slots),
            "qwen_note": self.qwen_note,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "PunchRow":
        def clean_slots(value) -> list[Optional[str]]:
            out: list[Optional[str]] = [None] * SLOT_COUNT
            if isinstance(value, (list, tuple)):
                for index, item in enumerate(value[:SLOT_COUNT]):
                    if isinstance(item, str):
                        out[index] = normalize_time(item)
            return out

        raw_date = str(data.get("date") or "")
        parsed = parse_date(raw_date)
        date = parsed[0] if parsed else raw_date
        day = data.get("day")
        if parsed and day is None:
            day = parsed[2]
        try:
            day = int(day) if day is not None else None
        except (TypeError, ValueError):
            day = None
        flags = [str(flag) for flag in (data.get("flags") or [])]
        conf_raw = data.get("confidence") or []
        confidence: list[Optional[float]] = []
        for item in conf_raw[:SLOT_COUNT]:
            try:
                confidence.append(None if item is None else float(item))
            except (TypeError, ValueError):
                confidence.append(None)
        while len(confidence) < SLOT_COUNT:
            confidence.append(None)
        slots = clean_slots(data.get("slots"))
        tesseract = (
            clean_slots(data.get("tesseract_slots"))
            if data.get("tesseract_slots") is not None
            else list(slots)
        )
        qwen = clean_slots(data.get("qwen_slots")) if data.get("qwen_slots") is not None else None
        return cls(
            date=date,
            day=day,
            slots=slots,
            flags=flags,
            confidence=confidence,
            tesseract_slots=tesseract,
            qwen_slots=qwen,
            qwen_note=data.get("qwen_note"),
        )


@dataclass
class Card:
    path: str
    name: Optional[str]
    number: Optional[str]
    rows: list[PunchRow] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    raw_text: str = ""
    qwen_model: Optional[str] = None
    qwen_error: Optional[str] = None
    qwen_notes: list[str] = field(default_factory=list)
    skew: float = 0.0
    row_boxes: list[list[int]] = field(default_factory=list)

    def row_for_day(self, day: int) -> Optional[PunchRow]:
        for row in self.rows:
            if row.day == day:
                return row
        return None

    @property
    def flagged_rows(self) -> list[PunchRow]:
        return [r for r in self.rows if r.flags]

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "name": self.name,
            "number": self.number,
            "rows": [r.as_dict() for r in self.rows],
            "notes": list(self.notes),
            "raw_text": self.raw_text,
            "qwen_model": self.qwen_model,
            "qwen_error": self.qwen_error,
            "qwen_notes": list(self.qwen_notes),
            "skew": float(self.skew),
            "row_boxes": [list(box) for box in self.row_boxes],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Card":
        rows: list[PunchRow] = []
        for item in data.get("rows") or []:
            if isinstance(item, dict):
                rows.append(PunchRow.from_dict(item))
        name = data.get("name")
        number = data.get("number")
        boxes: list[list[int]] = []
        for item in data.get("row_boxes") or []:
            if isinstance(item, (list, tuple)) and len(item) == 4:
                try:
                    boxes.append([int(v) for v in item])
                except (TypeError, ValueError):
                    continue
        try:
            skew = float(data.get("skew") or 0.0)
        except (TypeError, ValueError):
            skew = 0.0
        return cls(
            path=str(data.get("path") or ""),
            name=str(name) if name is not None else None,
            number=str(number) if number is not None else None,
            rows=rows,
            notes=[str(note) for note in (data.get("notes") or [])],
            raw_text=str(data.get("raw_text") or ""),
            qwen_model=data.get("qwen_model"),
            qwen_error=data.get("qwen_error"),
            qwen_notes=[str(note) for note in (data.get("qwen_notes") or [])],
            skew=skew,
            row_boxes=boxes,
        )


def configure_tesseract() -> None:
    """Point pytesseract at Tesseract, or raise a readable error."""
    env_cmd = os.environ.get("TESSERACT_CMD")
    if env_cmd and Path(env_cmd).exists():
        pytesseract.pytesseract.tesseract_cmd = env_cmd
        return
    if shutil.which("tesseract"):
        return
    for candidate in (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    ):
        if Path(candidate).exists():
            pytesseract.pytesseract.tesseract_cmd = candidate
            return
    raise RuntimeError(
        "Tesseract was not found. Install Tesseract-OCR or set the "
        "TESSERACT_CMD environment variable to tesseract.exe."
    )


def normalize_time(text: str) -> Optional[str]:
    """Return ``HH:MM`` (24-hour) or None if the text is not a valid time."""
    m = STRICT_TIME_RE.match((text or "").strip())
    if not m:
        return None
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def parse_date(text: str) -> Optional[tuple[str, int, int]]:
    """Parse a card date token such as ``01/06``.

    Returns ``(normalised_date, month, day)`` or None.
    """
    raw = (text or "").strip().strip(".,:;")
    # Tesseract sometimes reads the leading zero of a date as '@' or 'O'.
    raw = re.sub(r"^[@O](?=\d{1,2}/)", "0", raw)
    m = DATE_RE.match(raw)
    if not m:
        return None
    month, day = int(m.group(1)), int(m.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return f"{month:02d}/{day:02d}", month, day


def _words_from_image(gray: np.ndarray) -> list[Word]:
    data = pytesseract.image_to_data(
        gray, config="--psm 6", output_type=pytesseract.Output.DICT
    )
    words: list[Word] = []
    for i, raw in enumerate(data.get("text", [])):
        text = (raw or "").strip()
        if not text:
            continue
        try:
            conf = float(data["conf"][i])
        except (KeyError, TypeError, ValueError):
            conf = -1.0
        if conf < 0:
            continue
        words.append(
            Word(
                text=text,
                conf=conf,
                left=int(data["left"][i]),
                top=int(data["top"][i]),
                width=int(data["width"][i]),
                height=int(data["height"][i]),
                line=(
                    int(data.get("block_num", [0] * len(data["text"]))[i]),
                    int(data.get("par_num", [0] * len(data["text"]))[i]),
                    int(data.get("line_num", [0] * len(data["text"]))[i]),
                ),
            )
        )
    return words


def _estimate_skew(words: list[Word]) -> float:
    """Estimate the angle of text lines in degrees (OpenCV rotation sense)."""
    lines: dict[tuple[int, int, int], list[Word]] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)
    angles: list[float] = []
    for line_words in lines.values():
        if len(line_words) < 3:
            continue
        xs = np.array([w.cx for w in line_words], dtype=float)
        ys = np.array([w.cy for w in line_words], dtype=float)
        if float(np.ptp(xs)) < 50:
            continue
        slope, _ = np.polyfit(xs, ys, 1)
        angle = math.degrees(math.atan(float(slope)))
        if abs(angle) <= 12:
            angles.append(angle)
    return float(np.median(angles)) if angles else 0.0


def _rotate_gray(gray: np.ndarray, angle: float) -> np.ndarray:
    h, w = gray.shape[:2]
    matrix = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, 1.0)
    border = int(np.median(gray))
    return cv2.warpAffine(
        gray,
        matrix,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=border,
    )


def _score_words(words: list[Word]) -> float:
    dates: set[str] = set()
    time_score = 0.0
    for word in words:
        text = word.text.strip()
        parsed = parse_date(text)
        if parsed and word.conf >= 30:
            dates.add(parsed[0])
        if STRICT_TIME_RE.match(text) and word.conf >= 30:
            time_score += 1.0 + word.conf / 100.0
        elif word.conf >= 30:
            # Valid times embedded in a garbled token are worth a little, but
            # far less than a clean token.
            for _ in TIME_RE.finditer(text):
                time_score += 0.2
    return len(dates) * 100.0 + time_score * 10.0


def _raw_text_from_words(words: list[Word]) -> str:
    """Reassemble OCR text by line so we do not need a second Tesseract call."""
    lines: dict[tuple[int, int, int], list[Word]] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)
    ordered = sorted(lines.values(), key=lambda ws: min(w.top for w in ws))
    return "\n".join(
        " ".join(w.text for w in sorted(ws, key=lambda w: w.left)) for ws in ordered
    )


def _ocr_best(gray: np.ndarray) -> tuple[np.ndarray, list[Word], float]:
    """OCR the image, auto-deskewing when the text lines are tilted."""
    configure_tesseract()
    processed = cv2.medianBlur(gray, 3)
    words = _words_from_image(processed)
    skew = _estimate_skew(words)
    best_score = _score_words(words)
    best = (processed, words, skew)

    if abs(skew) > 0.25:
        # The skew estimate from word boxes is approximate; try a few nearby
        # angles and keep whichever lets Tesseract read the most of the table.
        base = round(skew * 20.0) / 20.0
        seen: list[float] = []
        for offset in (-0.1, -0.05, 0.0, 0.05, 0.1):
            angle = base + offset
            if any(abs(angle - s) < 0.02 for s in seen):
                continue
            seen.append(angle)
            rotated = _rotate_gray(gray, angle)
            candidate = cv2.medianBlur(rotated, 3)
            candidate_words = _words_from_image(candidate)
            score = _score_words(candidate_words)
            if score > best_score + 1e-6:
                best_score = score
                best = (candidate, candidate_words, angle)
    return best


def _cluster_centers(values: list[float], gap: float = 45.0) -> list[tuple[float, int]]:
    if not values:
        return []
    values = sorted(values)
    clusters: list[list[float]] = [[values[0]]]
    for value in values[1:]:
        if value - clusters[-1][-1] <= gap:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    return [(float(np.median(c)), len(c)) for c in clusters]


def _header_line_words(words: list[Word]) -> list[Word]:
    """Find the DATE / IN / OUT header line, if Tesseract read it."""
    lines: dict[tuple[int, int, int], list[Word]] = {}
    for word in words:
        lines.setdefault(word.line, []).append(word)
    best: list[Word] = []
    for line_words in lines.values():
        upper = [w for w in line_words if w.text.strip().upper() in ("DATE", "IN", "OUT")]
        if len(upper) > len(best):
            best = upper
    return sorted(best, key=lambda w: w.left)


def _column_centers(words: list[Word]) -> list[float]:
    """Find the four printed time-column centres."""
    # Best source: the time tokens themselves in rows that were read cleanly.
    token_centers = [
        w.cx
        for w in words
        if w.conf >= COLUMN_CONF
        and STRICT_TIME_RE.match(w.text.strip())
        and 40 <= w.width <= 150
    ]
    clusters = [c for c in _cluster_centers(token_centers, gap=45.0) if c[1] >= 1]
    if len(clusters) == 4:
        return [c[0] for c in clusters]

    # Fallback: the IN / OUT header labels.
    header = [w for w in _header_line_words(words) if w.text.strip().upper() in ("IN", "OUT")]
    if len(header) == 4:
        return [w.cx for w in header]

    # Last resort: use clusters if there are some and fill the rest evenly.
    if clusters:
        centers = [c[0] for c in clusters]
        if len(centers) >= 2:
            step = (centers[-1] - centers[0]) / (len(centers) - 1)
            while len(centers) < 4:
                centers.append(centers[-1] + step)
            return centers[:4]
    return []


def _find_date_rows(words: list[Word]) -> list[tuple[Word, str, int, int]]:
    found: list[tuple[Word, str, int, int]] = []
    for word in words:
        if word.conf < 20:
            continue
        parsed = parse_date(word.text)
        if not parsed:
            continue
        date_text, month, day = parsed
        if any(abs(word.cy - other[0].cy) < 0.5 * max(word.height, other[0].height) for other in found):
            continue
        found.append((word, date_text, month, day))
    found.sort(key=lambda item: item[0].cy)
    return found


def _extract_name_number(text: str) -> tuple[Optional[str], Optional[str]]:
    flat = re.sub(r"\s+", " ", text or "")
    m = re.search(
        r"NAME\s*[:;.]?\s*(.*?)\s+NO\s*[:;.]?\s*([A-Za-z0-9@#-]+)",
        flat,
        re.IGNORECASE,
    )
    if m:
        name = m.group(1).strip(" :-")
        number = re.sub(r"^[@#](?=\d)", "0", m.group(2).strip())
        return (name or None), (number or None)
    m = re.search(
        r"NAME\s*[:;.]?\s*(.+?)\s+NO\b", text or "", re.IGNORECASE
    )
    if m:
        return m.group(1).strip(" :-") or None, None
    m = re.search(r"NAME\s*[:;.]?\s*(.+)", text or "", re.IGNORECASE)
    if m:
        return m.group(1).strip() or None, None
    return None, None


def _is_clean_time_token(word: Word) -> bool:
    return bool(STRICT_TIME_RE.match(word.text.strip()))


def read_card(path: str | os.PathLike) -> Card:
    """Read a card image and return a :class:`Card` with positional slots."""
    configure_tesseract()
    path = str(path)
    gray = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise ValueError(f"Cannot open card image: {path}")

    processed, words, used_skew = _ocr_best(gray)
    raw_text = _raw_text_from_words(words)
    name, number = _extract_name_number(raw_text)

    notes: list[str] = []
    date_rows = _find_date_rows(words)
    if not date_rows:
        notes.append("No date rows were found on the card.")

    centers = _column_centers(words)
    if len(centers) < SLOT_COUNT:
        notes.append("Could not locate all four punch columns on the card.")

    header_words = _header_line_words(words)
    header_bottom = max((w.bottom for w in header_words), default=0)

    # Prepare row state.
    row_state = []
    for date_word, date_text, month, day in date_rows:
        row_state.append(
            {
                "word": date_word,
                "date": date_text,
                "month": month,
                "day": day,
                "slots": [None] * SLOT_COUNT,
                "conf": [None] * SLOT_COUNT,
                "garbage": [False] * SLOT_COUNT,
                "conflict": [False] * SLOT_COUNT,
            }
        )

    row_boxes: list[list[int]] = []
    if row_state and len(centers) == SLOT_COUNT:
        spacings = [
            b["word"].cy - a["word"].cy
            for a, b in zip(row_state, row_state[1:])
            if b["word"].cy > a["word"].cy
        ]
        row_gap = float(np.median(spacings)) if spacings else 60.0
        row_tol = max(18.0, min(0.42 * row_gap, 32.0))
        row_band = max(16.0, min(0.38 * row_gap, 28.0))
        col_gap = float(np.median([b - a for a, b in zip(centers, centers[1:])]))
        date_word_ids = {id(item[0]) for item in date_rows}

        # Save a loose box around each row (date plus four time columns) so the
        # optional Qwen re-check can crop one row without re-running Tesseract.
        img_h, img_w = processed.shape[:2]
        box_x0 = max(0, int(min(state["word"].left for state in row_state) - 20))
        box_x1 = min(img_w, int(centers[-1] + col_gap * 0.65))
        for state in row_state:
            cy = state["word"].cy
            row_boxes.append(
                [
                    box_x0,
                    max(0, int(cy - row_gap * 0.48)),
                    box_x1,
                    min(img_h, int(cy + row_gap * 0.48)),
                ]
            )

        def nearest_row(y: float) -> Optional[dict]:
            best_row = min(row_state, key=lambda r: abs(y - r["word"].cy))
            if abs(y - best_row["word"].cy) <= row_tol * 1.15:
                return best_row
            return None

        def nearest_col(x: float) -> Optional[int]:
            col = int(np.argmin([abs(x - c) for c in centers]))
            if abs(x - centers[col]) <= max(col_gap * 0.72, 60.0):
                return col
            return None

        # Pass 1: assign recognised time tokens to row/column by position.
        for word in words:
            if id(word) in date_word_ids:
                continue
            if header_bottom and word.cy < header_bottom - 4:
                continue
            matches = list(TIME_RE.finditer(word.text))
            if matches:
                row = nearest_row(word.cy)
                if row is not None:
                    for match in matches:
                        value = f"{int(match.group(1)):02d}:{match.group(2)}"
                        frac = (match.start() + match.end()) / 2.0 / max(1, len(word.text))
                        x = word.left + word.width * frac
                        col = nearest_col(x)
                        if col is None:
                            continue
                        current = row["slots"][col]
                        if current is None:
                            row["slots"][col] = value
                            row["conf"][col] = word.conf
                        elif current != value:
                            row["conflict"][col] = True

            # Mark leftover/garbled text overlapping cells with no value yet.
            leftover = TIME_RE.sub("", word.text).strip(" -.,:;/\\|()[]")
            is_clean = bool(matches) and not leftover
            if is_clean:
                continue
            for row in row_state:
                rcy = row["word"].cy
                if word.bottom < rcy - row_band or word.top > rcy + row_band:
                    continue
                for ci, cx in enumerate(centers):
                    c_lo = cx - col_gap * 0.55
                    c_hi = cx + col_gap * 0.55
                    if word.right > c_lo and word.left < c_hi:
                        row["garbage"][ci] = True

    # Build rows with flags.
    dates_seen: dict[str, int] = {}
    for state in row_state:
        dates_seen[state["date"]] = dates_seen.get(state["date"], 0) + 1

    rows: list[PunchRow] = []
    for state in row_state:
        flags: list[str] = []
        for ci in range(SLOT_COUNT):
            value = state["slots"][ci]
            if value is None:
                if len(centers) < SLOT_COUNT:
                    flags.append(f"unclear reading: {SLOT_LABELS[ci]}")
                elif state["garbage"][ci]:
                    flags.append(f"unclear reading: {SLOT_LABELS[ci]}")
                else:
                    flags.append(f"missing punch: {SLOT_LABELS[ci]}")
            else:
                if state["conflict"][ci]:
                    flags.append(f"unclear reading: {SLOT_LABELS[ci]}")
                conf = state["conf"][ci]
                if conf is not None and conf < TIME_LOW_CONF:
                    flags.append(
                        f"low confidence: {SLOT_LABELS[ci]} read as {value} "
                        f"({int(round(conf))}%)"
                    )
        if state["word"].conf < DATE_LOW_CONF:
            flags.append(
                f"low confidence date: {state['date']} ({int(round(state['word'].conf))}%)"
            )
        values = [s for s in state["slots"] if s is not None]
        if len(values) > 1 and values != sorted(values):
            flags.append("times out of order")
        if not values:
            flags.append("no punches read")
        if dates_seen[state["date"]] > 1:
            flags.append("duplicate date")

        confs = [None if c is None else round(float(c), 1) for c in state["conf"]]
        slots = list(state["slots"])
        rows.append(
            PunchRow(
                date=state["date"],
                day=state["day"],
                slots=slots,
                flags=flags,
                confidence=confs,
                tesseract_slots=list(slots),
            )
        )

    if name is None and number is None:
        notes.append("Could not read NAME/NO from the card.")

    return Card(
        path=path,
        name=name,
        number=number,
        rows=rows,
        notes=notes,
        raw_text=raw_text,
        skew=float(used_skew),
        row_boxes=row_boxes,
    )


def compare_with_key(card: Card, key: dict[str, list[str]]) -> tuple[int, int, int]:
    """Compare a card with an answer key.

    Returns ``(matched_punches, total_punches, dates_read)``.
    """
    by_date = {row.date: row for row in card.rows}
    matched = 0
    total = 0
    for date, expected in key.items():
        total += len(expected)
        row = by_date.get(date)
        if row is None:
            continue
        for index, value in enumerate(expected):
            if index < len(row.slots) and row.slots[index] == value:
                matched += 1
    dates_read = sum(1 for date in key if date in by_date)
    return matched, total, dates_read


def read_card_dict(path: str | os.PathLike) -> dict:
    """Convenience helper for JSON output."""
    return read_card(path).as_dict()
