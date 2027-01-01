"""Local SQLite sessions and a small batch queue for card photos.

Each session is completely separate: its own photo copies, card readings,
target employee choices, and workbook path.  A card is identified by the
SHA-256 of its image file, so the same photo is never counted twice inside a
session.  The GUI shows one count: the number of unique cards in the session.

Nothing here talks to the network or changes the workbook.  Saving cards to
Excel still goes through :mod:`timecard.workbook` with its backup/lock checks.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from .card_reader import Card

MAX_BATCH_PHOTOS = 20
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}

STATUS_QUEUED = "queued"
STATUS_REVIEWING = "reviewing"
STATUS_SAVED = "saved"
STATUS_DONE = "done"
STATUS_SKIPPED = "skipped"
PENDING_STATUSES = (STATUS_QUEUED, STATUS_REVIEWING)

_STATUS_LABELS = {
    STATUS_QUEUED: "Waiting",
    STATUS_REVIEWING: "In review",
    STATUS_SAVED: "Saved to Excel",
    STATUS_DONE: "Done (no changes)",
    STATUS_SKIPPED: "Skipped",
}


def default_data_dir() -> Path:
    """Folder for the local sessions database and copied card photos."""
    override = os.environ.get("TIMECARD_DATA_DIR")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "TimecardScanner"
    return Path.home() / ".timecard-scanner"


def default_db_path() -> Path:
    return default_data_dir() / "sessions.db"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _encode_choices(choices: Optional[dict[tuple[int, int], str]]) -> str:
    out: dict[str, str] = {}
    for (day, slot), value in (choices or {}).items():
        out[f"{int(day)},{int(slot)}"] = str(value)
    return json.dumps(out, sort_keys=True)


def _decode_choices(raw: Optional[str]) -> dict[tuple[int, int], str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    out: dict[tuple[int, int], str] = {}
    if isinstance(data, dict):
        for key, value in data.items():
            try:
                day_text, slot_text = str(key).split(",", 1)
                out[(int(day_text), int(slot_text))] = str(value)
            except (ValueError, TypeError):
                continue
    return out


@dataclass
class SessionInfo:
    id: int
    name: str
    workbook_path: Optional[str]
    created_at: str
    updated_at: str


@dataclass
class CardRecord:
    id: int
    session_id: int
    sha256: str
    source_path: str
    image_path: str
    name: Optional[str]
    number: Optional[str]
    status: str
    card: Optional[Card]
    target_sheet: Optional[str]
    target_name_row: Optional[int]
    choices: dict[tuple[int, int], str] = field(default_factory=dict)
    error: Optional[str] = None
    backup_path: Optional[str] = None
    imported_at: str = ""
    saved_at: Optional[str] = None
    updated_at: str = ""

    @property
    def source_name(self) -> str:
        return Path(self.source_path).name

    @property
    def status_label(self) -> str:
        return _STATUS_LABELS.get(self.status, self.status)


@dataclass
class ImportResult:
    added: list[CardRecord]
    duplicates: list[str]
    skipped: list[str] = field(default_factory=list)


class SessionStore:
    """SQLite-backed local session store."""

    def __init__(self, db_path: str | os.PathLike | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.db_path))
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self._init_schema()

    def close(self) -> None:
        try:
            self.connection.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "SessionStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _init_schema(self) -> None:
        with self.connection:
            self.connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    workbook_path TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS cards (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    sha256 TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    image_path TEXT NOT NULL,
                    name TEXT,
                    number TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    card_json TEXT,
                    target_sheet TEXT,
                    target_name_row INTEGER,
                    choices_json TEXT,
                    error TEXT,
                    backup_path TEXT,
                    imported_at TEXT NOT NULL,
                    saved_at TEXT,
                    updated_at TEXT NOT NULL,
                    UNIQUE(session_id, sha256)
                );
                CREATE INDEX IF NOT EXISTS idx_cards_session
                    ON cards(session_id, id);
                """
            )

    # ------------------------------------------------------------- sessions
    def _session_from_row(self, row: sqlite3.Row) -> SessionInfo:
        return SessionInfo(
            id=int(row["id"]),
            name=str(row["name"]),
            workbook_path=row["workbook_path"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def create_session(
        self, name: Optional[str] = None, workbook_path: Optional[str] = None
    ) -> SessionInfo:
        now = _now()
        if not name:
            count = int(
                self.connection.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
            )
            name = f"Session {count + 1}"
        with self.connection:
            cursor = self.connection.execute(
                "INSERT INTO sessions(name, workbook_path, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (name.strip() or "Session", workbook_path, now, now),
            )
            session_id = int(cursor.lastrowid)
        return SessionInfo(
            id=session_id,
            name=name.strip() or "Session",
            workbook_path=workbook_path,
            created_at=now,
            updated_at=now,
        )

    def list_sessions(self) -> list[SessionInfo]:
        rows = self.connection.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC, id DESC"
        ).fetchall()
        return [self._session_from_row(row) for row in rows]

    def get_session(self, session_id: int) -> Optional[SessionInfo]:
        row = self.connection.execute(
            "SELECT * FROM sessions WHERE id = ?", (int(session_id),)
        ).fetchone()
        return self._session_from_row(row) if row is not None else None

    def touch_session(self, session_id: int) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (_now(), int(session_id)),
            )

    def set_session_workbook(self, session_id: int, workbook_path: Optional[str]) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE sessions SET workbook_path = ?, updated_at = ? WHERE id = ?",
                (workbook_path, _now(), int(session_id)),
            )

    def delete_session(self, session_id: int) -> None:
        """Remove a session row and its copied photos (used by tests/cleanup)."""
        with self.connection:
            self.connection.execute(
                "DELETE FROM sessions WHERE id = ?", (int(session_id),)
            )
        image_dir = self.db_path.parent / "images" / f"session-{int(session_id)}"
        if image_dir.exists():
            shutil.rmtree(image_dir, ignore_errors=True)

    # ---------------------------------------------------------------- cards
    def _record_from_row(self, row: sqlite3.Row) -> CardRecord:
        card: Optional[Card] = None
        if row["card_json"]:
            try:
                data = json.loads(row["card_json"])
                if isinstance(data, dict):
                    card = Card.from_dict(data)
            except (TypeError, ValueError):
                card = None
        return CardRecord(
            id=int(row["id"]),
            session_id=int(row["session_id"]),
            sha256=str(row["sha256"]),
            source_path=str(row["source_path"]),
            image_path=str(row["image_path"]),
            name=row["name"],
            number=row["number"],
            status=str(row["status"]),
            card=card,
            target_sheet=row["target_sheet"],
            target_name_row=(
                int(row["target_name_row"])
                if row["target_name_row"] is not None
                else None
            ),
            choices=_decode_choices(row["choices_json"]),
            error=row["error"],
            backup_path=row["backup_path"],
            imported_at=str(row["imported_at"]),
            saved_at=row["saved_at"],
            updated_at=str(row["updated_at"]),
        )

    def get_card(self, card_id: int) -> Optional[CardRecord]:
        row = self.connection.execute(
            "SELECT * FROM cards WHERE id = ?", (int(card_id),)
        ).fetchone()
        return self._record_from_row(row) if row is not None else None

    def list_cards(self, session_id: int) -> list[CardRecord]:
        rows = self.connection.execute(
            "SELECT * FROM cards WHERE session_id = ? ORDER BY id",
            (int(session_id),),
        ).fetchall()
        return [self._record_from_row(row) for row in rows]

    def unique_card_count(self, session_id: int) -> int:
        return int(
            self.connection.execute(
                "SELECT COUNT(*) FROM cards WHERE session_id = ?",
                (int(session_id),),
            ).fetchone()[0]
        )

    def pending_count(self, session_id: int) -> int:
        return int(
            self.connection.execute(
                "SELECT COUNT(*) FROM cards WHERE session_id = ? "
                "AND status IN (?, ?)",
                (int(session_id), STATUS_QUEUED, STATUS_REVIEWING),
            ).fetchone()[0]
        )

    def _store_image(self, session_id: int, source: Path, sha256: str) -> Path:
        image_dir = self.db_path.parent / "images" / f"session-{int(session_id)}"
        image_dir.mkdir(parents=True, exist_ok=True)
        suffix = source.suffix.lower() or ".img"
        target = image_dir / f"{sha256}{suffix}"
        if not target.exists():
            shutil.copy2(source, target)
        return target

    def import_photos(
        self, session_id: int, paths: Iterable[str | os.PathLike]
    ) -> ImportResult:
        """Copy up to 20 photos into the session, skipping duplicate images."""
        photo_paths = [Path(p) for p in paths]
        if len(photo_paths) > MAX_BATCH_PHOTOS:
            raise ValueError(
                f"Please choose at most {MAX_BATCH_PHOTOS} photos per batch "
                f"(you chose {len(photo_paths)})."
            )
        added: list[CardRecord] = []
        duplicates: list[str] = []
        skipped: list[str] = []
        seen_hashes: set[str] = set()
        image_dir = self.db_path.parent / "images" / f"session-{int(session_id)}"

        for source in photo_paths:
            if not source.exists() or not source.is_file():
                skipped.append(str(source))
                continue
            sha256 = _sha256_file(source)
            if sha256 in seen_hashes:
                duplicates.append(str(source))
                continue
            existing = self.connection.execute(
                "SELECT id FROM cards WHERE session_id = ? AND sha256 = ?",
                (int(session_id), sha256),
            ).fetchone()
            if existing is not None:
                duplicates.append(str(source))
                continue
            seen_hashes.add(sha256)
            stored = self._store_image(session_id, source, sha256)
            now = _now()
            with self.connection:
                cursor = self.connection.execute(
                    "INSERT INTO cards(session_id, sha256, source_path, image_path, "
                    "status, imported_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        int(session_id),
                        sha256,
                        str(source.resolve()),
                        str(stored),
                        STATUS_QUEUED,
                        now,
                        now,
                    ),
                )
                card_id = int(cursor.lastrowid)
                self.connection.execute(
                    "UPDATE sessions SET updated_at = ? WHERE id = ?",
                    (now, int(session_id)),
                )
            record = self.get_card(card_id)
            if record is not None:
                added.append(record)
        return ImportResult(added=added, duplicates=duplicates, skipped=skipped)

    def find_card_by_photo(
        self, session_id: int, path: str | os.PathLike
    ) -> Optional[CardRecord]:
        """Find an existing card in this session by source path or image bytes."""
        source = Path(path)
        resolved = str(source.resolve())
        row = self.connection.execute(
            "SELECT * FROM cards WHERE session_id = ? AND source_path = ? "
            "ORDER BY id LIMIT 1",
            (int(session_id), resolved),
        ).fetchone()
        if row is not None:
            return self._record_from_row(row)
        if not source.is_file():
            return None
        sha256 = _sha256_file(source)
        row = self.connection.execute(
            "SELECT * FROM cards WHERE session_id = ? AND sha256 = ?",
            (int(session_id), sha256),
        ).fetchone()
        return self._record_from_row(row) if row is not None else None

    def next_pending_card(
        self, session_id: int, exclude_id: Optional[int] = None
    ) -> Optional[CardRecord]:
        query = (
            "SELECT * FROM cards WHERE session_id = ? AND status IN (?, ?) "
        )
        params: list[object] = [
            int(session_id),
            STATUS_QUEUED,
            STATUS_REVIEWING,
        ]
        if exclude_id is not None:
            query += "AND id != ? "
            params.append(int(exclude_id))
        query += "ORDER BY CASE status WHEN ? THEN 0 ELSE 1 END, id LIMIT 1"
        params.append(STATUS_REVIEWING)
        row = self.connection.execute(query, tuple(params)).fetchone()
        return self._record_from_row(row) if row is not None else None

    def first_pending_card(self, session_id: int) -> Optional[CardRecord]:
        """First queued card, for starting a new batch in order."""
        row = self.connection.execute(
            "SELECT * FROM cards WHERE session_id = ? AND status = ? "
            "ORDER BY id LIMIT 1",
            (int(session_id), STATUS_QUEUED),
        ).fetchone()
        return self._record_from_row(row) if row is not None else None

    def start_card(self, card_id: int) -> Optional[CardRecord]:
        with self.connection:
            self.connection.execute(
                "UPDATE cards SET status = ?, updated_at = ? WHERE id = ? "
                "AND status IN (?, ?)",
                (
                    STATUS_REVIEWING,
                    _now(),
                    int(card_id),
                    STATUS_QUEUED,
                    STATUS_REVIEWING,
                ),
            )
        return self.get_card(card_id)

    def save_card_state(
        self,
        card_id: int,
        card: Optional[Card],
        *,
        choices: Optional[dict[tuple[int, int], str]] = None,
        target_sheet: Optional[str] = None,
        target_name_row: Optional[int] = None,
        status: Optional[str] = None,
        error: Optional[str] = None,
    ) -> Optional[CardRecord]:
        """Persist the reading, choices, target, and status after each change."""
        existing = self.get_card(card_id)
        if existing is None:
            return None
        now = _now()
        card_json = (
            json.dumps(card.as_dict(), ensure_ascii=False)
            if card is not None
            else None
        )
        name = card.name if card is not None else existing.name
        number = card.number if card is not None else existing.number
        choices_json = (
            _encode_choices(choices)
            if choices is not None
            else _encode_choices(existing.choices)
        )
        sheet = target_sheet if target_sheet is not None else existing.target_sheet
        name_row = (
            target_name_row
            if target_name_row is not None
            else existing.target_name_row
        )
        new_status = status or existing.status
        with self.connection:
            self.connection.execute(
                "UPDATE cards SET name = ?, number = ?, card_json = ?, "
                "choices_json = ?, target_sheet = ?, target_name_row = ?, "
                "status = ?, error = ?, updated_at = ? WHERE id = ?",
                (
                    name,
                    number,
                    card_json,
                    choices_json,
                    sheet,
                    name_row,
                    new_status,
                    error,
                    now,
                    int(card_id),
                ),
            )
            self.connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, existing.session_id),
            )
        return self.get_card(card_id)

    def set_card_choices(
        self, card_id: int, choices: dict[tuple[int, int], str]
    ) -> None:
        with self.connection:
            self.connection.execute(
                "UPDATE cards SET choices_json = ?, updated_at = ? WHERE id = ?",
                (_encode_choices(choices), _now(), int(card_id)),
            )

    def set_card_target(
        self,
        card_id: int,
        sheet: Optional[str],
        name_row: Optional[int],
    ) -> None:
        existing = self.get_card(card_id)
        if existing is None:
            return
        now = _now()
        with self.connection:
            self.connection.execute(
                "UPDATE cards SET target_sheet = ?, target_name_row = ?, "
                "updated_at = ? WHERE id = ?",
                (sheet, name_row, now, int(card_id)),
            )
            self.connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, existing.session_id),
            )

    def set_card_status(
        self,
        card_id: int,
        status: str,
        *,
        error: Optional[str] = None,
        backup_path: Optional[str] = None,
        saved_at: Optional[str] = None,
    ) -> Optional[CardRecord]:
        now = _now()
        existing = self.get_card(card_id)
        if existing is None:
            return None
        with self.connection:
            self.connection.execute(
                "UPDATE cards SET status = ?, error = ?, backup_path = ?, "
                "saved_at = ?, updated_at = ? WHERE id = ?",
                (
                    status,
                    error,
                    backup_path if backup_path is not None else existing.backup_path,
                    saved_at if saved_at is not None else existing.saved_at,
                    now,
                    int(card_id),
                ),
            )
            self.connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (now, existing.session_id),
            )
        return self.get_card(card_id)

    def mark_saved(self, card_id: int, backup_path: Optional[str] = None) -> Optional[CardRecord]:
        return self.set_card_status(
            card_id,
            STATUS_SAVED,
            error=None,
            backup_path=backup_path,
            saved_at=_now(),
        )

    def skip_card(self, card_id: int) -> Optional[CardRecord]:
        return self.set_card_status(card_id, STATUS_SKIPPED)

    def mark_done(self, card_id: int) -> Optional[CardRecord]:
        return self.set_card_status(card_id, STATUS_DONE, error=None)
