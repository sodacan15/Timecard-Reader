"""PySide6 review window for the local timecard scanner.

The window shows the card photo beside its extracted punches, lets the user
pick the target employee block, shows current Excel values next to card
values, and saves only the cells the user confirms (with a backup first).

It also keeps separate local sessions (SQLite), a small one-at-a-time batch
queue (up to 20 photos per import), and an optional local Qwen re-check for
flagged rows.  Qwen readings are always shown beside Tesseract's and are only
used when the user chooses them.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .card_reader import Card, SLOT_LABELS, read_card
from .changes import (
    CHOICE_CARD,
    CHOICE_CLEAR,
    CHOICE_KEEP,
    Change,
    UnmatchedRow,
    build_changes,
    changes_to_updates,
)
from .qwen_check import flagged_slots, recheck_card
from .sessions import (
    MAX_BATCH_PHOTOS,
    STATUS_DONE,
    STATUS_QUEUED,
    STATUS_REVIEWING,
    STATUS_SAVED,
    STATUS_SKIPPED,
    CardRecord,
    SessionInfo,
    SessionStore,
)
from .workbook import (
    Block,
    TimecardIndex,
    WorkbookChangedError,
    WorkbookOpenError,
    find_block,
    index_workbook,
    parse_time,
    save_updates,
)

FLAG_ROW_BG = QColor("#fff3cd")
MISSING_BG = QColor("#f8d7da")
GOOD_BG = QColor("#ffffff")
QWEN_BG = QColor("#e7f1ff")
QUEUE_SAVED_COLOR = QColor("#1b6e20")
QUEUE_SKIP_COLOR = QColor("#777777")
QUEUE_ACTIVE_COLOR = QColor("#1f4e8c")


class QwenReviewDialog(QDialog):
    """Show Tesseract and Qwen readings side by side and let the user pick."""

    def __init__(self, card: Card, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Qwen re-check — choose readings")
        self.resize(700, 430)
        self.card = card
        self.entries: list[tuple[int, int, QComboBox]] = []

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Qwen re-read only the flagged cells. Nothing changes unless you pick it. "
            "Keep current is the default for every cell."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["Date", "Slot", "Tesseract", "Qwen", "Decision"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        header = self.table.horizontalHeader()
        for col in range(4):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)

        t_slots_by_row = []
        for row_index, row in enumerate(card.rows):
            if row.qwen_slots is None:
                continue
            t_slots = row.tesseract_slots or row.slots
            t_slots_by_row.append(row_index)
            for slot in flagged_slots(row):
                t_value = t_slots[slot]
                q_value = row.qwen_slots[slot]
                current = row.slots[slot]
                r = self.table.rowCount()
                self.table.insertRow(r)

                date_item = QTableWidgetItem(row.date)
                date_item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(r, 0, date_item)
                slot_item = QTableWidgetItem(SLOT_LABELS[slot])
                self.table.setItem(r, 1, slot_item)
                t_item = QTableWidgetItem(t_value if t_value is not None else "(blank)")
                t_item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(r, 2, t_item)
                q_item = QTableWidgetItem(q_value if q_value is not None else "(blank)")
                q_item.setTextAlignment(Qt.AlignCenter)
                if q_value != t_value:
                    q_item.setBackground(QWEN_BG)
                self.table.setItem(r, 3, q_item)

                combo = QComboBox()
                combo.addItem(f"Keep current: {current or 'blank'}", "keep")
                combo.addItem(f"Use Qwen: {q_value or 'blank'}", "qwen")
                combo.addItem("Leave blank", "blank")
                combo.setToolTip(
                    f"Tesseract: {t_value or '(blank)'}\n"
                    f"Qwen: {q_value or '(blank)'}\n"
                    f"Card cell now: {current or '(blank)'}"
                )
                self.table.setCellWidget(r, 4, combo)
                self.entries.append((row_index, slot, combo))

        if not self.entries:
            empty = QLabel("Qwen did not return a reading for any flagged cell.")
            empty.setWordWrap(True)
            layout.addWidget(empty)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        ok_button = buttons.button(QDialogButtonBox.Ok)
        if ok_button is not None:
            ok_button.setText("Apply choices")
        cancel_button = buttons.button(QDialogButtonBox.Cancel)
        if cancel_button is not None:
            cancel_button.setText("Close")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def decisions(self) -> list[tuple[int, int, str]]:
        chosen: list[tuple[int, int, str]] = []
        for row_index, slot, combo in self.entries:
            code = str(combo.currentData() or "keep")
            if code != "keep":
                chosen.append((row_index, slot, code))
        return chosen


class _QwenWorker(QThread):
    """Run the slow local Qwen request without freezing the review window."""

    progress = Signal(str)
    succeeded = Signal(dict)
    failed = Signal(str)

    def __init__(self, card_data: dict, image_path: str, parent=None) -> None:
        super().__init__(parent)
        self._card_data = card_data
        self._image_path = image_path

    def run(self) -> None:  # noqa: D401 - QThread method
        try:
            card = Card.from_dict(self._card_data)
            recheck_card(
                card,
                image_path=self._image_path,
                progress=self.progress.emit,
            )
            self.succeeded.emit(card.as_dict())
        except Exception as exc:  # noqa: BLE001 - report any worker failure
            self.failed.emit(str(exc))


class ReviewWindow(QMainWindow):
    def __init__(self, store: Optional[SessionStore] = None) -> None:
        super().__init__()
        self.setWindowTitle("Timecard Scanner — Local Review")
        self.resize(1320, 900)

        self._owns_store = store is None
        self.store = store if store is not None else SessionStore()
        self.session: Optional[SessionInfo] = None
        self.current_record: Optional[CardRecord] = None

        self.card: Optional[Card] = None
        self.card_path: Optional[str] = None
        self._card_pixmap: Optional[QPixmap] = None
        self.workbook_path: Optional[str] = None
        self.index: Optional[TimecardIndex] = None
        self.block: Optional[Block] = None
        self.changes: list[Change] = []
        self.unmatched: list[UnmatchedRow] = []
        self.choices: dict[tuple[int, int], str] = {}

        self._updating = False
        self._updating_sessions = False
        self._loading_record = False
        self._qwen_thread: Optional[_QwenWorker] = None
        self._qwen_progress: Optional[QProgressDialog] = None

        self._build_ui()
        self._init_sessions()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        session_row = QHBoxLayout()
        session_row.addWidget(QLabel("Session:"))
        self.session_combo = QComboBox()
        self.session_combo.setMinimumWidth(170)
        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        session_row.addWidget(self.session_combo)
        self.new_session_btn = QPushButton("New Session…")
        self.new_session_btn.clicked.connect(self._on_new_session)
        session_row.addWidget(self.new_session_btn)
        self.unique_label = QLabel("Unique cards in this session: 0")
        self.unique_label.setStyleSheet("font-weight: 600;")
        session_row.addWidget(self.unique_label)
        session_row.addStretch(1)
        self.open_wb_btn = QPushButton("Open Workbook…")
        self.open_wb_btn.clicked.connect(self.open_workbook_dialog)
        self.wb_path_label = QLabel("No workbook loaded")
        self.wb_path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        session_row.addWidget(self.open_wb_btn)
        session_row.addWidget(self.wb_path_label, 1)
        root.addLayout(session_row)

        card_row = QHBoxLayout()
        self.add_photos_btn = QPushButton("Add Photos (up to 20)…")
        self.add_photos_btn.clicked.connect(self.add_photos_dialog)
        self.open_card_btn = QPushButton("Open Card…")
        self.open_card_btn.clicked.connect(self.open_card_dialog)
        self.card_path_label = QLabel("No card loaded")
        self.card_path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        card_row.addWidget(self.add_photos_btn)
        card_row.addWidget(self.open_card_btn)
        card_row.addWidget(self.card_path_label, 1)
        root.addLayout(card_row)

        target_row = QHBoxLayout()
        self.card_info_label = QLabel("Card: —")
        self.card_info_label.setStyleSheet("font-weight: 600;")
        target_row.addWidget(self.card_info_label)
        target_row.addSpacing(18)
        target_row.addWidget(QLabel("Target employee block:"))
        self.target_combo = QComboBox()
        self.target_combo.setMinimumWidth(340)
        self.target_combo.currentIndexChanged.connect(self._on_target_changed)
        target_row.addWidget(self.target_combo)
        target_row.addStretch(1)
        root.addLayout(target_row)

        queue_box = QGroupBox(
            "Batch queue — cards are read one at a time and saved one at a time"
        )
        queue_layout = QHBoxLayout(queue_box)
        self.queue_list = QListWidget()
        self.queue_list.setMaximumHeight(84)
        self.queue_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.queue_list.itemDoubleClicked.connect(
            lambda item: self._load_record(int(item.data(Qt.UserRole)))
        )
        queue_layout.addWidget(self.queue_list, 1)
        queue_buttons = QVBoxLayout()
        self.open_selected_btn = QPushButton("Open selected")
        self.open_selected_btn.clicked.connect(self._on_open_selected)
        self.next_waiting_btn = QPushButton("Open next waiting")
        self.next_waiting_btn.clicked.connect(self._open_next_waiting)
        self.finish_card_btn = QPushButton("Finish card (no save)")
        self.finish_card_btn.clicked.connect(self._finish_current_card)
        queue_buttons.addWidget(self.open_selected_btn)
        queue_buttons.addWidget(self.next_waiting_btn)
        queue_buttons.addWidget(self.finish_card_btn)
        queue_layout.addLayout(queue_buttons)
        root.addWidget(queue_box)

        self.status_label = QLabel("Open a workbook and add card photos to begin.")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("color: #444;")
        root.addWidget(self.status_label)

        splitter = QSplitter(Qt.Horizontal)
        root.addWidget(splitter, 1)

        # Left: card image
        left = QWidget()
        left.setMinimumWidth(400)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        self.image_scroll = QScrollArea()
        self.image_scroll.setWidgetResizable(True)
        self.image_label = QLabel("Card image")
        self.image_label.setAlignment(Qt.AlignTop | Qt.AlignHCenter)
        self.image_scroll.setWidget(self.image_label)
        left_layout.addWidget(self.image_scroll)
        splitter.addWidget(left)

        # Right: tables
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)

        card_box = QGroupBox(
            "Card readings (double-click a time to correct it as HH:MM)"
        )
        card_box_layout = QVBoxLayout(card_box)
        self.card_table = QTableWidget(0, 8)
        self.card_table.setHorizontalHeaderLabels(
            [
                "Date",
                "Day",
                "IN #1",
                "OUT #1",
                "IN #2",
                "OUT #2",
                "Qwen re-check",
                "Flags",
            ]
        )
        self.card_table.verticalHeader().setVisible(False)
        self.card_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.card_table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        self.card_table.itemChanged.connect(self._on_card_item_changed)
        header = self.card_table.horizontalHeader()
        for col in range(7):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(7, QHeaderView.Stretch)
        card_box_layout.addWidget(self.card_table, 1)

        qwen_row = QHBoxLayout()
        self.qwen_btn = QPushButton("Re-check flagged rows with Qwen")
        self.qwen_btn.clicked.connect(self.run_qwen_check)
        self.qwen_btn.setEnabled(False)
        self.qwen_review_btn = QPushButton("Review Qwen readings…")
        self.qwen_review_btn.clicked.connect(self.review_qwen_readings)
        self.qwen_review_btn.setEnabled(False)
        self.qwen_status_label = QLabel(
            "Tesseract reads first. Qwen only re-checks flagged rows and never "
            "changes a reading unless you choose it."
        )
        self.qwen_status_label.setWordWrap(True)
        self.qwen_status_label.setStyleSheet("color: #555;")
        qwen_row.addWidget(self.qwen_btn)
        qwen_row.addWidget(self.qwen_review_btn)
        qwen_row.addWidget(self.qwen_status_label, 1)
        card_box_layout.addLayout(qwen_row)
        right_layout.addWidget(card_box, 1)

        changes_box = QGroupBox(
            "Changes to the workbook (pick Card or Excel for each cell)"
        )
        changes_layout = QVBoxLayout(changes_box)
        self.changes_table = QTableWidget(0, 5)
        self.changes_table.setHorizontalHeaderLabels(
            ["Day", "Slot", "Excel now", "Card", "Decision"]
        )
        self.changes_table.verticalHeader().setVisible(False)
        self.changes_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.changes_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        cheader = self.changes_table.horizontalHeader()
        for col in range(4):
            cheader.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        cheader.setSectionResizeMode(4, QHeaderView.Stretch)
        changes_layout.addWidget(self.changes_table)

        action_row = QHBoxLayout()
        self.use_all_btn = QPushButton("Use card for all differences")
        self.use_all_btn.clicked.connect(self._use_all_card)
        self.keep_all_btn = QPushButton("Keep Excel for all")
        self.keep_all_btn.clicked.connect(self._keep_all)
        self.save_btn = QPushButton("Save to Excel…")
        self.save_btn.clicked.connect(self.save_to_excel)
        self.save_btn.setEnabled(False)
        action_row.addWidget(self.use_all_btn)
        action_row.addWidget(self.keep_all_btn)
        action_row.addStretch(1)
        action_row.addWidget(self.save_btn)
        changes_layout.addLayout(action_row)
        right_layout.addWidget(changes_box, 1)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([410, 890])

    # ---------------------------------------------------------- session setup
    def _init_sessions(self) -> None:
        sessions = self.store.list_sessions()
        if not sessions:
            created = self.store.create_session()
            sessions = [created]
        self._refresh_session_combo(select_id=sessions[0].id)
        self._load_session(sessions[0].id)

    def _refresh_session_combo(self, select_id: Optional[int] = None) -> None:
        self._updating_sessions = True
        self.session_combo.blockSignals(True)
        self.session_combo.clear()
        selected_index = 0
        for index, session in enumerate(self.store.list_sessions()):
            self.session_combo.addItem(session.name, session.id)
            if select_id is not None and session.id == select_id:
                selected_index = index
        if self.session_combo.count():
            self.session_combo.setCurrentIndex(selected_index)
        self.session_combo.blockSignals(False)
        self._updating_sessions = False

    def _load_session(self, session_id: int) -> None:
        session = self.store.get_session(session_id)
        if session is None:
            return
        self.session = session
        self._clear_card_view()
        self._clear_workbook_view()
        self._refresh_session_combo(select_id=session.id)
        if session.workbook_path:
            if Path(session.workbook_path).exists():
                self._load_workbook(
                    session.workbook_path,
                    remember=False,
                    announce_error=False,
                )
            else:
                self._set_status(
                    f"Workbook for this session was not found: {session.workbook_path}",
                    "#8a5a00",
                )
        self._refresh_queue()
        if not Path(session.workbook_path or "").exists():
            self._set_status(
                f"Session: {session.name}. Add card photos or open the workbook "
                "for this session."
            )

    def _on_session_changed(self, _index: int) -> None:
        if self._updating_sessions:
            return
        session_id = self.session_combo.currentData()
        if session_id is not None and (
            self.session is None or int(session_id) != self.session.id
        ):
            self._load_session(int(session_id))

    def _on_new_session(self) -> None:
        count = len(self.store.list_sessions())
        name, ok = QInputDialog.getText(
            self, "New session", "Session name:", text=f"Session {count + 1}"
        )
        if not ok:
            return
        name = name.strip()
        if not name:
            QMessageBox.warning(self, "New session", "Please enter a session name.")
            return
        session = self.store.create_session(name=name)
        self._refresh_session_combo(select_id=session.id)
        self._load_session(session.id)

    # -------------------------------------------------------------- helpers
    def _set_status(self, text: str, color: str = "#444") -> None:
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {color};")
        QApplication.processEvents()

    def _set_wait(self, busy: bool) -> None:
        if busy:
            QApplication.setOverrideCursor(Qt.WaitCursor)
        else:
            QApplication.restoreOverrideCursor()
        QApplication.processEvents()

    def _refresh_card_image(self) -> None:
        """Scale the card photo to fit the left pane without cropping."""
        if self._card_pixmap is None or self._card_pixmap.isNull():
            return
        available_w = max(200, self.image_scroll.viewport().width() - 6)
        available_h = max(200, self.image_scroll.viewport().height() - 6)
        scaled = self._card_pixmap.scaled(
            available_w,
            available_h,
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
        self.image_label.setPixmap(scaled)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt method name
        super().resizeEvent(event)
        self._refresh_card_image()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt method name
        if self._qwen_thread is not None and self._qwen_thread.isRunning():
            QMessageBox.information(
                self,
                "Qwen re-check is running",
                "Please wait for the local Qwen re-check to finish, then close "
                "the window. Your Tesseract reading is already saved in this "
                "session.",
            )
            event.ignore()
            return
        if self._owns_store:
            self.store.close()
        super().closeEvent(event)

    # ---------------------------------------------------------- clearing/UI
    def _clear_card_view(self) -> None:
        self.card = None
        self.card_path = None
        self.current_record = None
        self._card_pixmap = None
        self.choices.clear()
        self.card_path_label.setText("No card loaded")
        self.card_info_label.setText("Card: —")
        self.image_label.setPixmap(QPixmap())
        self.image_label.setText("Card image")
        self.card_table.setRowCount(0)
        self.changes = []
        self.unmatched = []
        self.changes_table.setRowCount(0)
        self.save_btn.setEnabled(False)
        self.save_btn.setText("Save to Excel…")
        self._refresh_qwen_controls()

    def _clear_workbook_view(self) -> None:
        self.workbook_path = None
        self.index = None
        self.block = None
        self.wb_path_label.setText("No workbook loaded")
        self._updating = True
        self.target_combo.clear()
        self.target_combo.addItem("— choose employee block —", None)
        self._updating = False

    # --------------------------------------------------------------- loading
    def open_card_dialog(self) -> None:
        start_dir = str(Path(self.card_path).parent) if self.card_path else os.getcwd()
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open card photo",
            start_dir,
            "Card images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff);;All files (*.*)",
        )
        if path:
            self.open_card(path)

    def add_photos_dialog(self) -> None:
        if self.session is None:
            return
        start_dir = str(Path(self.card_path).parent) if self.card_path else os.getcwd()
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            f"Add card photos (up to {MAX_BATCH_PHOTOS} per batch)",
            start_dir,
            "Card images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp);;All files (*.*)",
        )
        if not paths:
            return
        if len(paths) > MAX_BATCH_PHOTOS:
            QMessageBox.warning(
                self,
                "Too many photos",
                f"Please choose at most {MAX_BATCH_PHOTOS} photos per batch "
                f"(you chose {len(paths)}).",
            )
            return
        self._add_photos(paths)

    def _add_photos(self, paths: list[str]) -> None:
        if self.session is None:
            return
        self._set_wait(True)
        try:
            result = self.store.import_photos(self.session.id, paths)
        except Exception as exc:  # noqa: BLE001
            self._set_wait(False)
            QMessageBox.critical(self, "Could not add photos", str(exc))
            self._set_status(f"Could not add photos: {exc}", "#a00")
            return
        finally:
            self._set_wait(False)
        self._refresh_queue()
        duplicate_note = ""
        if result.duplicates:
            duplicate_note = (
                f" {len(result.duplicates)} duplicate photo(s) skipped "
                "(already in this session)."
            )
        if result.skipped:
            duplicate_note += f" {len(result.skipped)} file(s) could not be read."
        if not result.added:
            self._set_status(
                "No new cards were added." + duplicate_note,
                "#8a5a00" if duplicate_note else "#444",
            )
            return
        # Process one at a time: only the first new card is read now; the rest
        # stay queued until the user finishes or saves the current card.
        current_active = (
            self.current_record is not None
            and self.current_record.status in (STATUS_REVIEWING, STATUS_QUEUED)
        )
        if not current_active:
            self._load_record(result.added[0].id)
            if duplicate_note:
                self._set_status(
                    self.status_label.text() + duplicate_note, "#8a5a00"
                )
        else:
            count = self.store.unique_card_count(self.session.id)
            self._set_status(
                f"Added {len(result.added)} unique card(s) to the queue."
                f"{duplicate_note} Unique cards in this session: {count}. "
                "Save or finish the current card, then open the next waiting card.",
                "#8a5a00",
            )

    def open_workbook_dialog(self) -> None:
        start_dir = (
            str(Path(self.workbook_path).parent)
            if self.workbook_path
            else os.getcwd()
        )
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open payroll workbook",
            start_dir,
            "Excel workbooks (*.xlsx *.xlsm);;All files (*.*)",
        )
        if path:
            self.open_workbook(path)

    def open_card(self, path: str) -> None:
        """Open one card photo into the current session."""
        if self.session is None:
            return
        result = self.store.import_photos(self.session.id, [path])
        if result.added:
            self._refresh_queue()
            self._load_record(result.added[0].id)
            return
        existing = self.store.find_card_by_photo(self.session.id, path)
        if existing is not None:
            if self.current_record is None or self.current_record.id != existing.id:
                self._load_record(existing.id)
            self._set_status(
                f"This photo is already card #{existing.id} in this session "
                f"({existing.status_label}): {existing.source_name}.",
                "#8a5a00",
            )
            return
        self._set_status(f"Could not open card photo: {path}", "#a00")

    def open_workbook(self, path: str) -> None:
        self._load_workbook(path, remember=True, announce_error=True)

    def _load_workbook(
        self, path: str, *, remember: bool, announce_error: bool = True
    ) -> bool:
        self._set_status(f"Reading workbook layout: {Path(path).name}…")
        self._set_wait(True)
        try:
            index = index_workbook(path)
        except Exception as exc:  # noqa: BLE001
            self._set_wait(False)
            if announce_error:
                QMessageBox.critical(self, "Could not open workbook", str(exc))
            self._set_status(f"Workbook was not loaded: {exc}", "#a00")
            return False
        finally:
            self._set_wait(False)

        self.workbook_path = path
        self.index = index
        self.wb_path_label.setText(path)
        if remember and self.session is not None:
            self.store.set_session_workbook(self.session.id, path)
            self.session = self.store.get_session(self.session.id) or self.session
        self.choices.clear()

        self._updating = True
        self.target_combo.clear()
        self.target_combo.addItem("— choose employee block —", None)
        for block in index.blocks:
            label = f"{block.sheet} row {block.name_row} · {block.display_name}"
            if block.schedule:
                label += f"  [{block.schedule}]"
            self.target_combo.addItem(label, block)
        self._updating = False
        self.block = None

        if not index.blocks:
            self._set_status(
                "No employee timecard blocks were found in this workbook.", "#a00"
            )
            self._rebuild_changes()
            return True

        if self.current_record is not None:
            if not self._select_target_from_record(self.current_record):
                self._auto_select_target()
        elif self.card is not None:
            self._auto_select_target()
        self._rebuild_changes()
        if self.current_record is not None:
            self._persist_current_card()
        return True

    def _select_target_from_record(self, record: CardRecord) -> bool:
        if self.index is None:
            return False
        if record.target_sheet is None or record.target_name_row is None:
            return False
        for i in range(self.target_combo.count()):
            block = self.target_combo.itemData(i)
            if (
                isinstance(block, Block)
                and block.sheet == record.target_sheet
                and block.name_row == record.target_name_row
            ):
                self._updating = True
                self.target_combo.setCurrentIndex(i)
                self._updating = False
                self.block = block
                return True
        return False

    def _load_record(self, record_id: int) -> None:
        if self.session is None:
            return
        record = self.store.get_card(record_id)
        if record is None or record.session_id != self.session.id:
            return
        if (
            self.current_record is not None
            and self.current_record.id == record.id
            and self.card is not None
        ):
            return
        record = self.store.start_card(record.id) or record
        self._clear_card_view()
        self._refresh_queue()
        self._set_status(
            f"Reading card with Tesseract: {record.source_name}…"
        )
        self._set_wait(True)
        self._loading_record = True
        try:
            card = record.card
            newly_read = False
            if card is None:
                try:
                    card = read_card(record.image_path)
                except Exception as exc:  # noqa: BLE001
                    self.store.save_card_state(
                        record.id, None, status=record.status, error=str(exc)
                    )
                    QMessageBox.critical(self, "Could not read card", str(exc))
                    self._set_status("Card was not loaded.", "#a00")
                    self._refresh_queue()
                    return
                newly_read = True

            self.current_record = record
            self.card = card
            self.card_path = record.image_path
            self.choices = dict(record.choices)
            self.card_path_label.setText(
                f"{record.source_name}   ({record.source_path})"
            )
            self.card_info_label.setText(
                f"Card: {card.name or '?'}   No: {card.number or '?'}"
            )

            pixmap = QPixmap(record.image_path)
            self._card_pixmap = pixmap if not pixmap.isNull() else None
            if self._card_pixmap is not None:
                self._refresh_card_image()
            else:
                self.image_label.setText("Image preview not available")

            self._populate_card_table()
            if self.index is not None:
                if not self._select_target_from_record(record):
                    self._auto_select_target()
            self._rebuild_changes()

            target_sheet = self.block.sheet if self.block is not None else None
            target_row = self.block.name_row if self.block is not None else None
            updated = self.store.save_card_state(
                record.id,
                card,
                choices=self.choices,
                target_sheet=target_sheet,
                target_name_row=target_row,
                status=record.status or STATUS_REVIEWING,
            )
            if target_sheet is None:
                self.store.set_card_target(record.id, None, None)
            if updated is not None:
                self.current_record = updated
                # Keep the queue's "In review" label current.
                self._refresh_queue()
            if newly_read:
                self._set_status(
                    self._card_summary(card), "#8a5a00" if card.flagged_rows or card.notes else "#1b6e20"
                )
            else:
                flagged = len(card.flagged_rows)
                self._set_status(
                    self._card_summary(card), "#8a5a00" if flagged or card.notes else "#1b6e20"
                )
        finally:
            self._loading_record = False
            self._set_wait(False)

    def _card_summary(self, card: Card) -> str:
        flagged = len(card.flagged_rows)
        notes = (" " + " ".join(card.notes)) if card.notes else ""
        qwen = ""
        if card.qwen_error:
            qwen = " Qwen re-check did not run (Tesseract reading is unchanged)."
        return (
            f"Read {len(card.rows)} date row(s), {flagged} row(s) flagged for review."
            f"{qwen}{notes}"
        )

    def _auto_select_target(self) -> None:
        if self.index is None:
            return
        self._updating = True
        self.target_combo.setCurrentIndex(0)
        self._updating = False
        self.block = None
        if self.card is None:
            return
        matches = self.index.find(self.card.name)
        if len(matches) == 1:
            target = matches[0]
            for i in range(self.target_combo.count()):
                block = self.target_combo.itemData(i)
                if (
                    block is not None
                    and block.sheet == target.sheet
                    and block.name_row == target.name_row
                ):
                    self._updating = True
                    self.target_combo.setCurrentIndex(i)
                    self._updating = False
                    self.block = block
                    break
        elif len(matches) > 1:
            self._set_status(
                f"Card name {self.card.name!r} appears more than once in the workbook. "
                "Pick the correct employee block above.",
                "#8a5a00",
            )
        else:
            suggestions = self.index.fuzzy(self.card.name)
            hint = ""
            if suggestions:
                hint = " Closest: " + "; ".join(
                    f"{b.sheet}: {b.display_name}" for _score, b in suggestions[:3]
                )
            self._set_status(
                f"Card name {self.card.name!r} is not in the workbook.{hint} "
                "Choose the employee block to update above (no changes are saved until you click Save).",
                "#8a5a00",
            )

    def _on_target_changed(self, _index: int) -> None:
        if self._updating or self._loading_record:
            return
        block = self.target_combo.currentData()
        self.block = block if isinstance(block, Block) else None
        self.choices.clear()
        self._rebuild_changes()
        self._persist_current_card(activate=True)

    # ------------------------------------------------------------- queue UI
    def _refresh_queue(self) -> None:
        self.queue_list.clear()
        records: list[CardRecord] = []
        if self.session is not None:
            records = self.store.list_cards(self.session.id)
        for record in records:
            name = record.card.name if record.card is not None else record.name
            title = (
                f"{record.source_name}  —  {name or 'not read yet'}  ·  "
                f"{record.status_label}"
            )
            item = QListWidgetItem(title)
            item.setData(Qt.UserRole, record.id)
            tooltip = (
                f"Source: {record.source_path}\nStatus: {record.status_label}\n"
                f"Imported: {record.imported_at}"
            )
            if record.saved_at:
                tooltip += f"\nSaved: {record.saved_at}"
            if record.backup_path:
                tooltip += f"\nBackup: {record.backup_path}"
            if record.error:
                tooltip += f"\nError: {record.error}"
            item.setToolTip(tooltip)
            if record.status == STATUS_SAVED:
                item.setForeground(QUEUE_SAVED_COLOR)
            elif record.status in (STATUS_DONE, STATUS_SKIPPED):
                item.setForeground(QUEUE_SKIP_COLOR)
            elif self.current_record is not None and record.id == self.current_record.id:
                item.setForeground(QUEUE_ACTIVE_COLOR)
            self.queue_list.addItem(item)
            if self.current_record is not None and record.id == self.current_record.id:
                self.queue_list.setCurrentItem(item)
        self.unique_label.setText(
            f"Unique cards in this session: {len(records)}"
        )
        self._refresh_queue_buttons()

    def _refresh_queue_buttons(self) -> None:
        self.finish_card_btn.setEnabled(
            self.current_record is not None
            and self.current_record.status in (STATUS_QUEUED, STATUS_REVIEWING)
        )

    def _on_open_selected(self) -> None:
        item = self.queue_list.currentItem()
        if item is None:
            self._set_status("Select a card in the batch queue first.", "#8a5a00")
            return
        self._load_record(int(item.data(Qt.UserRole)))

    def _open_next_waiting(self) -> None:
        if self.session is None:
            return
        exclude = self.current_record.id if self.current_record is not None else None
        record = self.store.next_pending_card(self.session.id, exclude_id=exclude)
        if record is None:
            self._set_status("No other waiting cards in this session.", "#8a5a00")
            return
        self._load_record(record.id)

    def _open_next_after_card(self) -> bool:
        if self.session is None:
            return False
        record = self.store.next_pending_card(self.session.id)
        if record is None:
            return False
        if self.current_record is not None and record.id == self.current_record.id:
            return False
        self._load_record(record.id)
        return True

    def _finish_current_card(self) -> None:
        if self.current_record is None:
            return
        try:
            updates = self.current_updates()
        except ValueError:
            updates = []
        if updates:
            answer = QMessageBox.question(
                self,
                "Finish card without saving",
                f"{len(updates)} selected change(s) have not been saved to Excel.\n\n"
                "Mark this card done without saving?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        updated = self.store.mark_done(self.current_record.id)
        if updated is not None:
            self.current_record = updated
        self._persist_current_card()
        self._refresh_queue()
        if not self._open_next_after_card():
            self._refresh_qwen_controls()
            self._set_status(
                "Card marked done. No waiting cards left in this session.", "#444"
            )

    # ----------------------------------------------------------- card table
    def _populate_card_table(self) -> None:
        self._updating = True
        table = self.card_table
        table.blockSignals(True)
        table.setRowCount(0)
        if self.card is not None:
            for row in self.card.rows:
                r = table.rowCount()
                table.insertRow(r)
                date_item = QTableWidgetItem(row.date)
                date_item.setFlags(date_item.flags() & ~Qt.ItemIsEditable)
                date_item.setTextAlignment(Qt.AlignCenter)
                table.setItem(r, 0, date_item)
                day_item = QTableWidgetItem("" if row.day is None else str(row.day))
                day_item.setFlags(day_item.flags() & ~Qt.ItemIsEditable)
                day_item.setTextAlignment(Qt.AlignCenter)
                table.setItem(r, 1, day_item)
                for slot in range(4):
                    value = row.slots[slot]
                    item = QTableWidgetItem(value or "")
                    item.setTextAlignment(Qt.AlignCenter)
                    if value is None:
                        item.setBackground(MISSING_BG)
                    tip = "Double-click to enter a time as HH:MM (or clear the cell)."
                    if row.qwen_slots is not None:
                        tip += (
                            f"\nTesseract read: {value or '(blank)'}"
                            f"\nQwen read: {row.qwen_slots[slot] or '(blank)'}"
                        )
                    item.setToolTip(tip)
                    table.setItem(r, 2 + slot, item)

                qwen_item = QTableWidgetItem()
                if row.qwen_slots is not None:
                    qwen_item.setText(
                        "  ".join(value or "—" for value in row.qwen_slots)
                    )
                    qwen_tip = f"Local Qwen model: {self.card.qwen_model or 'qwen'}"
                    if row.qwen_note:
                        qwen_tip += f"\nNote: {row.qwen_note}"
                    diffs = [
                        slot
                        for slot in flagged_slots(row)
                        if row.qwen_slots[slot] != row.slots[slot]
                    ]
                    if diffs:
                        qwen_tip += (
                            "\nDiffers on: "
                            + ", ".join(SLOT_LABELS[slot] for slot in diffs)
                            + "\nOpen 'Review Qwen readings…' to choose."
                        )
                        qwen_item.setForeground(QColor("#1f4e8c"))
                        qwen_item.setBackground(QWEN_BG)
                    else:
                        qwen_tip += "\nAgrees with the current reading on flagged cells."
                    qwen_item.setToolTip(qwen_tip)
                else:
                    qwen_item.setText("")
                qwen_item.setTextAlignment(Qt.AlignCenter)
                qwen_item.setFlags(qwen_item.flags() & ~Qt.ItemIsEditable)
                table.setItem(r, 6, qwen_item)

                flags_item = QTableWidgetItem(", ".join(row.flags))
                flags_item.setFlags(flags_item.flags() & ~Qt.ItemIsEditable)
                flags_item.setToolTip("\n".join(row.flags))
                if row.flags:
                    flags_item.setForeground(QColor("#8a3b12"))
                table.setItem(r, 7, flags_item)
                if row.flags:
                    for col in range(8):
                        item = table.item(r, col)
                        if item is None:
                            continue
                        if item.background().color() == MISSING_BG:
                            continue
                        if col == 6 and item.background().color() == QWEN_BG:
                            continue
                        item.setBackground(FLAG_ROW_BG)
        table.blockSignals(False)
        self._updating = False
        self._refresh_qwen_controls()

    def _apply_slot_value(self, row_index: int, slot: int, value: Optional[str]) -> None:
        if self.card is None or not (0 <= row_index < len(self.card.rows)):
            return
        row = self.card.rows[row_index]
        row.slots[slot] = value
        label = SLOT_LABELS[slot]
        row.flags = [
            flag
            for flag in row.flags
            if label not in flag
            and flag not in ("times out of order", "no punches read")
        ]
        values = [v for v in row.slots if v is not None]
        if len(values) > 1 and values != sorted(values):
            row.flags.append("times out of order")
        if not values:
            row.flags.append("no punches read")

    def _on_card_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating or self.card is None:
            return
        col = item.column()
        if col < 2 or col > 5:
            return
        row_index = item.row()
        slot = col - 2
        if row_index >= len(self.card.rows):
            return
        row = self.card.rows[row_index]
        raw = item.text().strip()
        if raw == "":
            new_value: Optional[str] = None
        else:
            parsed = parse_time(raw)
            if parsed is None:
                self._updating = True
                item.setText(row.slots[slot] or "")
                self._updating = False
                self._set_status(
                    f"'{raw}' is not a time. Enter a 24-hour time such as 07:55, or leave it blank.",
                    "#a00",
                )
                return
            new_value = parsed.strftime("%H:%M")

        self._updating = True
        self._apply_slot_value(row_index, slot, new_value)
        item.setText(new_value or "")
        item.setBackground(
            MISSING_BG
            if new_value is None
            else (FLAG_ROW_BG if row.flags else GOOD_BG)
        )
        flags_item = self.card_table.item(row_index, 7)
        if flags_item is not None:
            flags_item.setText(", ".join(row.flags))
            flags_item.setToolTip("\n".join(row.flags))
            flags_item.setForeground(
                QColor("#8a3b12") if row.flags else QColor("#000000")
            )
        self._updating = False

        self._rebuild_changes()
        self._persist_current_card(activate=True)
        self._refresh_qwen_controls()

    # ---------------------------------------------------------- Qwen UI
    def _refresh_qwen_controls(self) -> None:
        running = self._qwen_thread is not None
        has_flags = self.card is not None and bool(self.card.flagged_rows)
        has_qwen = self.card is not None and any(
            row.qwen_slots is not None for row in self.card.rows
        )
        self.qwen_btn.setEnabled(has_flags and not running)
        self.qwen_review_btn.setEnabled(has_qwen and not running)
        if self.card is None:
            self.qwen_status_label.setText(
                "Tesseract reads first. Qwen only re-checks flagged rows and never "
                "changes a reading unless you choose it."
            )
            self.qwen_status_label.setStyleSheet("color: #555;")
            self.qwen_status_label.setToolTip("")
            return
        if running:
            self.qwen_status_label.setText(
                "Qwen is re-reading flagged rows locally. Tesseract reading stays usable."
            )
            self.qwen_status_label.setStyleSheet("color: #8a5a00;")
            return
        if self.card.qwen_error:
            self.qwen_status_label.setText(
                "Qwen re-check did not run. Tesseract reading is unchanged and usable."
            )
            self.qwen_status_label.setStyleSheet("color: #a00;")
            self.qwen_status_label.setToolTip(self.card.qwen_error)
            return
        if has_qwen:
            checked = sum(
                1 for row in self.card.rows if row.qwen_slots is not None
            )
            self.qwen_status_label.setText(
                f"Qwen re-checked {checked} flagged row(s). Use 'Review Qwen readings…' "
                "to pick between Tesseract and Qwen."
            )
            self.qwen_status_label.setStyleSheet("color: #1f4e8c;")
            notes = "\n".join(self.card.qwen_notes)
            self.qwen_status_label.setToolTip(
                f"Model: {self.card.qwen_model or 'qwen'}\n{notes}".strip()
            )
            return
        if has_flags:
            self.qwen_status_label.setText(
                "Flagged rows found. Use 'Re-check flagged rows with Qwen' if you "
                "want a second local reading (can take 1–2 minutes on this computer)."
            )
            self.qwen_status_label.setStyleSheet("color: #8a5a00;")
            self.qwen_status_label.setToolTip("")
            return
        self.qwen_status_label.setText(
            "Tesseract read this card without flags; Qwen is not needed."
        )
        self.qwen_status_label.setStyleSheet("color: #1b6e20;")
        self.qwen_status_label.setToolTip("")

    def _on_qwen_progress(self, message: str) -> None:
        if self._qwen_progress is not None:
            self._qwen_progress.setLabelText(message)
        self._set_status(message)

    def _close_qwen_progress(self) -> None:
        if self._qwen_progress is not None:
            self._qwen_progress.close()
            self._qwen_progress.deleteLater()
            self._qwen_progress = None

    def run_qwen_check(self) -> None:
        if self.card is None or not self.card.flagged_rows:
            return
        if self._qwen_thread is not None:
            return
        image_path = self.card_path or self.card.path
        progress = QProgressDialog(
            "Checking Ollama and the local Qwen model…", "", 0, 0, self
        )
        progress.setWindowTitle("Qwen re-check (local)")
        progress.setWindowModality(Qt.WindowModal)
        progress.setCancelButton(None)
        progress.setMinimumDuration(0)
        progress.setMinimumWidth(500)
        progress.show()
        self._qwen_progress = progress

        worker = _QwenWorker(self.card.as_dict(), image_path, self)
        self._qwen_thread = worker
        worker.progress.connect(self._on_qwen_progress)
        worker.succeeded.connect(self._on_qwen_succeeded)
        worker.failed.connect(self._on_qwen_failed)
        worker.finished.connect(self._on_qwen_finished)
        self._refresh_qwen_controls()
        worker.start()

    def _on_qwen_succeeded(self, data: dict) -> None:
        self._close_qwen_progress()
        if self.card is None:
            return
        result = Card.from_dict(data)
        self.card = result
        self._populate_card_table()
        self._rebuild_changes()
        self._persist_current_card()
        self._refresh_qwen_controls()
        if self.card.qwen_error:
            message = self.card.qwen_error
            self._set_status(
                f"Qwen re-check did not run: {message} (Tesseract reading is unchanged.)",
                "#a00",
            )
            QMessageBox.warning(
                self,
                "Qwen re-check",
                "Qwen could not re-check this card.\n\n"
                f"{message}\n\nThe Tesseract reading is unchanged and still usable.",
            )
            return
        diffs = 0
        for row in self.card.rows:
            if row.qwen_slots is None:
                continue
            for slot in flagged_slots(row):
                if row.qwen_slots[slot] != row.slots[slot]:
                    diffs += 1
        if diffs == 0:
            self._set_status(
                "Qwen re-check finished and agreed with Tesseract on all flagged cells. "
                "Nothing was changed.",
                "#1b6e20",
            )
            return
        self._set_status(
            f"Qwen re-check finished. {diffs} flagged cell(s) differ; review both "
            "readings and choose which to use.",
            "#8a5a00",
        )
        self.review_qwen_readings()

    def _on_qwen_failed(self, message: str) -> None:
        self._close_qwen_progress()
        self._set_status(f"Qwen re-check failed: {message}", "#a00")
        QMessageBox.warning(self, "Qwen re-check", f"Qwen re-check failed:\n\n{message}")
        self._refresh_qwen_controls()

    def _on_qwen_finished(self) -> None:
        worker = self.sender()
        if worker is not None:
            worker.deleteLater()
        self._qwen_thread = None
        self._close_qwen_progress()
        self._refresh_qwen_controls()

    def review_qwen_readings(self) -> None:
        if self.card is None or not any(
            row.qwen_slots is not None for row in self.card.rows
        ):
            return
        dialog = QwenReviewDialog(self.card, self)
        if dialog.exec() == QDialog.Accepted:
            self._apply_qwen_decisions(dialog.decisions())

    def _apply_qwen_decisions(self, decisions: list[tuple[int, int, str]]) -> None:
        if self.card is None or not decisions:
            return
        changed = False
        for row_index, slot, code in decisions:
            if not (0 <= row_index < len(self.card.rows)):
                continue
            row = self.card.rows[row_index]
            if row.qwen_slots is None:
                continue
            if code == "qwen":
                self._apply_slot_value(row_index, slot, row.qwen_slots[slot])
                changed = True
            elif code == "blank":
                self._apply_slot_value(row_index, slot, None)
                changed = True
        if not changed:
            return
        self._populate_card_table()
        self._rebuild_changes()
        self._persist_current_card(activate=True)
        self._refresh_qwen_controls()
        self._set_status(
            "Applied your Qwen choices to the card reading. Review the workbook "
            "changes, then save.",
            "#8a5a00",
        )

    # ----------------------------------------------------------- persistence
    def _persist_current_card(self, *, activate: bool = False) -> None:
        if (
            self._loading_record
            or self.current_record is None
            or self.card is None
            or self.session is None
        ):
            return
        target_sheet = self.block.sheet if self.block is not None else None
        target_row = self.block.name_row if self.block is not None else None
        status = None
        if activate and self.current_record.status not in (
            STATUS_QUEUED,
            STATUS_REVIEWING,
        ):
            # A saved/done card that the user edits again is back in review.
            status = STATUS_REVIEWING
        try:
            updated = self.store.save_card_state(
                self.current_record.id,
                self.card,
                choices=self.choices,
                target_sheet=target_sheet,
                target_name_row=target_row,
                status=status,
            )
            if updated is not None:
                self.current_record = updated
                if target_sheet is None:
                    self.store.set_card_target(updated.id, None, None)
                    refreshed = self.store.get_card(updated.id)
                    if refreshed is not None:
                        self.current_record = refreshed
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Could not save session state: {exc}", "#a00")

    # -------------------------------------------------------- changes table
    def _rebuild_changes(self) -> None:
        if self.card is None or self.block is None:
            self.changes = []
            self.unmatched = []
            self._populate_changes_table()
            self._refresh_save_button()
            return
        self.changes, self.unmatched = build_changes(self.block, self.card)
        valid_keys = {change.key for change in self.changes}
        self.choices = {
            key: value for key, value in self.choices.items() if key in valid_keys
        }
        self._populate_changes_table()
        self._refresh_save_button()

    def _combo_options(self, change: Change) -> list[tuple[str, str]]:
        options: list[tuple[str, str]] = []
        if change.card_value is not None:
            options.append((CHOICE_CARD, f"Use card: {change.card_value}"))
        if change.excel_value is not None:
            options.append((CHOICE_KEEP, f"Keep Excel: {change.excel_value}"))
        else:
            options.append((CHOICE_KEEP, "Keep blank"))
        if change.excel_value is not None:
            options.append((CHOICE_CLEAR, "Clear cell"))
        return options

    def _populate_changes_table(self) -> None:
        self._updating = True
        table = self.changes_table
        table.setRowCount(0)
        for change in self.changes:
            r = table.rowCount()
            table.insertRow(r)
            day_item = QTableWidgetItem(str(change.day))
            day_item.setTextAlignment(Qt.AlignCenter)
            table.setItem(r, 0, day_item)
            slot_item = QTableWidgetItem(change.slot_label)
            slot_item.setToolTip(change.reason)
            table.setItem(r, 1, slot_item)
            excel_item = QTableWidgetItem(
                change.excel_value if change.excel_value is not None else "(blank)"
            )
            excel_item.setTextAlignment(Qt.AlignCenter)
            table.setItem(r, 2, excel_item)
            card_item = QTableWidgetItem(
                change.card_value if change.card_value is not None else "(no punch)"
            )
            card_item.setTextAlignment(Qt.AlignCenter)
            table.setItem(r, 3, card_item)

            combo = QComboBox()
            options = self._combo_options(change)
            for code, label in options:
                combo.addItem(label, code)
            selected = self.choices.get(change.key, change.default_choice)
            idx = 0
            for i, (code, _label) in enumerate(options):
                if code == selected:
                    idx = i
                    break
            combo.setCurrentIndex(idx)
            combo.currentIndexChanged.connect(
                lambda _i, c=combo, k=change.key, ch=change: self._on_choice_changed(
                    c, k, ch
                )
            )
            table.setCellWidget(r, 4, combo)

            tooltip = change.reason
            if change.flags:
                tooltip += "\n" + "\n".join(change.flags)
            table.item(r, 1).setToolTip(tooltip)
            combo.setToolTip(tooltip)
        self._updating = False

    def _on_choice_changed(
        self, combo: QComboBox, key: tuple[int, int], _change: Change
    ) -> None:
        if self._updating:
            return
        code = combo.currentData()
        if code:
            self.choices[key] = str(code)
        self._refresh_save_button()
        if self.current_record is not None:
            try:
                self.store.set_card_choices(self.current_record.id, self.choices)
            except Exception:  # noqa: BLE001
                pass

    def _use_all_card(self) -> None:
        for change in self.changes:
            if change.card_value is not None:
                self.choices[change.key] = CHOICE_CARD
        self._populate_changes_table()
        self._refresh_save_button()
        self._persist_current_card()

    def _keep_all(self) -> None:
        for change in self.changes:
            self.choices[change.key] = CHOICE_KEEP
        self._populate_changes_table()
        self._refresh_save_button()
        self._persist_current_card()

    def current_updates(self):
        if self.card is None or self.block is None:
            return []
        return changes_to_updates(self.changes, self.choices)

    def _refresh_save_button(self) -> None:
        try:
            updates = self.current_updates()
        except ValueError:
            updates = []
        unmatched_note = ""
        if self.unmatched:
            days = ", ".join(row.date for row in self.unmatched)
            unmatched_note = f"  Unmatched card row(s): {days}."
        if self.block is None:
            self.save_btn.setEnabled(False)
            self.save_btn.setText("Save to Excel…")
            if self.card is not None and self.index is not None:
                self._set_status(
                    "Choose the target employee block above before saving."
                    + unmatched_note,
                    "#8a5a00",
                )
            return
        if updates:
            self.save_btn.setEnabled(True)
            self.save_btn.setText(f"Save {len(updates)} change(s) to Excel…")
            self._set_status(
                f"Target: {self.block.sheet} row {self.block.name_row} — "
                f"{self.block.display_name}. Review the decisions, then save."
                + unmatched_note,
                "#8a5a00" if unmatched_note else "#444",
            )
        else:
            self.save_btn.setEnabled(False)
            self.save_btn.setText("Save to Excel…")
            self._set_status(
                f"Target: {self.block.sheet} row {self.block.name_row} — "
                f"{self.block.display_name}. No changes selected."
                + unmatched_note,
                "#8a5a00" if unmatched_note else "#444",
            )

    # ---------------------------------------------------------------- saving
    def save_to_excel(self) -> None:
        if self.card is None or self.block is None or self.workbook_path is None:
            return
        try:
            updates = self.current_updates()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid time", str(exc))
            return
        if not updates:
            return

        overwrites = sum(1 for u in updates if u.old_display is not None)
        message = (
            f"Apply {len(updates)} change(s) to {self.block.sheet} row "
            f"{self.block.name_row} — {self.block.display_name}?\n\n"
            f"{overwrites} cell(s) already have a value and will be overwritten.\n"
            f"A backup of the workbook will be created first."
        )
        answer = QMessageBox.question(
            self,
            "Save to Excel",
            message,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return

        target_block = self.block
        progress_dialog = QProgressDialog(
            "Preparing to save…", "", 0, 0, self
        )
        progress_dialog.setWindowTitle("Saving workbook")
        progress_dialog.setWindowModality(Qt.WindowModal)
        progress_dialog.setCancelButton(None)
        progress_dialog.setMinimumDuration(0)
        progress_dialog.setMinimumWidth(460)
        progress_dialog.show()

        def report_progress(message: str) -> None:
            progress_dialog.setLabelText(message)
            self._set_status(message)

        self._set_wait(True)
        try:
            result = save_updates(
                self.workbook_path,
                updates,
                progress=report_progress,
            )
        except WorkbookOpenError as exc:
            self._set_wait(False)
            progress_dialog.close()
            QMessageBox.warning(
                self,
                "Workbook is open in Excel",
                str(exc),
            )
            self._set_status(str(exc), "#a00")
            return
        except WorkbookChangedError as exc:
            self._set_wait(False)
            progress_dialog.close()
            QMessageBox.warning(self, "Workbook changed", str(exc))
            self._reload_index_preserving_target()
            return
        except Exception as exc:  # noqa: BLE001
            self._set_wait(False)
            progress_dialog.close()
            QMessageBox.critical(self, "Save failed", str(exc))
            self._set_status(f"Save failed: {exc}", "#a00")
            return
        finally:
            self._set_wait(False)
            progress_dialog.close()

        summary = f"Saved {result.changed} cell(s) to the workbook."
        if result.backup_path:
            summary += f"\nBackup: {result.backup_path}"

        # Persist the per-card "saved" state, including the backup path.
        if self.current_record is not None and self.session is not None:
            saved_record = self.store.mark_saved(
                self.current_record.id,
                str(result.backup_path) if result.backup_path else None,
            )
            if saved_record is not None:
                self.current_record = saved_record
            self._persist_current_card()
            self._refresh_queue()

        QMessageBox.information(self, "Saved", summary)
        self._reload_index_preserving_target(target_block)
        if not self._open_next_after_card():
            self._set_status(summary.replace("\n", "  "), "#1b6e20")

    def _reload_index_preserving_target(
        self, target_block: Optional[Block] = None
    ) -> None:
        if self.workbook_path is None:
            return
        try:
            new_index = index_workbook(self.workbook_path)
        except Exception as exc:  # noqa: BLE001
            self._set_status(f"Could not refresh workbook view: {exc}", "#a00")
            return
        self.index = new_index
        old_block = target_block or self.block
        self.choices.clear()
        self._updating = True
        self.target_combo.clear()
        self.target_combo.addItem("— choose employee block —", None)
        chosen = 0
        for i, block in enumerate(new_index.blocks, start=1):
            label = f"{block.sheet} row {block.name_row} · {block.display_name}"
            if block.schedule:
                label += f"  [{block.schedule}]"
            self.target_combo.addItem(label, block)
            if (
                old_block is not None
                and block.sheet == old_block.sheet
                and block.name_row == old_block.name_row
            ):
                chosen = i
                self.block = block
        self.target_combo.setCurrentIndex(chosen if chosen else 0)
        if not chosen:
            self.block = None
        self._updating = False
        self._rebuild_changes()


def launch(
    card_path: Optional[str] = None,
    workbook_path: Optional[str] = None,
    employee: Optional[str] = None,
    store: Optional[SessionStore] = None,
) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    window = ReviewWindow(store=store)
    window.show()
    if workbook_path and (
        not window.workbook_path
        or Path(window.workbook_path).resolve() != Path(workbook_path).resolve()
    ):
        window.open_workbook(workbook_path)
    if card_path:
        window.open_card(card_path)
    if employee and window.index is not None:
        try:
            target = find_block(window.index, employee=employee)
        except LookupError as exc:
            window._set_status(str(exc), "#a00")
        else:
            for i in range(window.target_combo.count()):
                block = window.target_combo.itemData(i)
                if (
                    block is not None
                    and block.sheet == target.sheet
                    and block.name_row == target.name_row
                ):
                    window._updating = True
                    window.target_combo.setCurrentIndex(i)
                    window._updating = False
                    window.block = block
                    window.choices.clear()
                    window._rebuild_changes()
                    window._persist_current_card()
                    break
    return app.exec()
