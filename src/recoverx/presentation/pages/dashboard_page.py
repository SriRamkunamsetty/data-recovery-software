"""Dashboard: quick actions, detected storage devices and recent sessions."""

from __future__ import annotations

import datetime
import logging
from collections.abc import Sequence
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from recoverx.infrastructure.storage.win32.discovery import WindowsDeviceEnumerator
from recoverx.presentation.async_util import run_async
from recoverx.presentation.device_view import DeviceRow, describe, format_size
from recoverx.presentation.pages.base import Page
from recoverx.presentation.widgets.core import (
    Badge,
    Button,
    Card,
    ElidedLabel,
    EmptyState,
    IconBadge,
    Skeleton,
    make_label,
)
from recoverx.services.session_service import SessionService

logger = logging.getLogger(__name__)

_STATUS_TONE = {"completed": "ok", "active": "accent", "cancelled": "warn", "failed": "bad"}


def _reflow(grid: QGridLayout, widgets: Sequence[QWidget], cols: int) -> None:
    for w in widgets:
        grid.removeWidget(w)
    for i, w in enumerate(widgets):
        grid.addWidget(w, i // cols, i % cols)
    for c in range(max(cols, 4)):
        grid.setColumnStretch(c, 1 if c < cols else 0)


class DashboardPage(Page):
    """Home page of the application."""

    start_recovery_requested = Signal()
    device_clicked = Signal(str)  # device_path
    resume_session_requested = Signal(str)  # session_id
    create_image_requested = Signal()
    view_reports_requested = Signal()

    def __init__(self, session_service: SessionService, parent: Any = None) -> None:
        super().__init__(
            "Dashboard",
            "Your recovery workspace: start a scan, pick up where you left off, or review reports.",
            "Dashboard Page",
            "Overview dashboard with quick start recovery actions, detected storage devices, "
            "and recent recovery sessions",
            parent,
        )
        self.session_service = session_service
        self._enumerator = WindowsDeviceEnumerator()
        self._action_cards: list[Card] = []
        self._device_widgets: list[QWidget] = []
        self._cols = 0
        self._build()
        self.refresh_devices()
        self.refresh_sessions()

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        self.header.action_row.addWidget(Badge("Read-only mode", "ok", dot=True))

        self.actions_grid = QGridLayout()
        self.actions_grid.setSpacing(16)
        self._action_cards = [
            self._action_card(
                "search",
                "primary",
                "Recover data",
                "Scan a USB drive, SD card or disk image for lost files.",
                "Start recovery",
                "primary",
                self.start_recovery_requested.emit,
            ),
            self._action_card(
                "history",
                "accent",
                "Resume session",
                "Reopen the most recent saved session and review its results.",
                "Resume",
                "secondary",
                self._on_resume_clicked,
            ),
            self._action_card(
                "disk",
                "primary",
                "Disk imaging",
                "Copy a failing drive to a raw .img file with bad-sector mapping first.",
                "Image disk",
                "secondary",
                self.create_image_requested.emit,
            ),
            self._action_card(
                "chart",
                "warn",
                "Reports",
                "Open the report for the current session and export it as JSON or HTML.",
                "View reports",
                "secondary",
                self.view_reports_requested.emit,
            ),
        ]
        self.resume_btn: Button = self._action_card_buttons[1]
        self.image_btn: Button = self._action_card_buttons[2]
        host = QWidget()
        host.setLayout(self.actions_grid)
        self.content_layout.addWidget(host)

        # devices
        head = QHBoxLayout()
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(make_label("Detected storage devices", "h2"))
        col.addWidget(
            make_label(
                "Only devices Windows reports are listed. Nothing is read until you choose one.",
                "caption",
                wrap=True,
            )
        )
        head.addLayout(col, 1)
        self.refresh_btn = Button("Refresh", "secondary", "refresh", compact=True)
        self.refresh_btn.clicked.connect(self.refresh_devices)
        head.addWidget(self.refresh_btn, 0, Qt.AlignmentFlag.AlignTop)
        hw = QWidget()
        hw.setLayout(head)
        self.content_layout.addWidget(hw)

        self.devices_grid = QGridLayout()
        self.devices_grid.setSpacing(16)
        self.devices_host = QWidget()
        self.devices_host.setLayout(self.devices_grid)
        self.content_layout.addWidget(self.devices_host)

        # sessions
        sh = QHBoxLayout()
        sc = QVBoxLayout()
        sc.setSpacing(2)
        sc.addWidget(make_label("Recent sessions", "h2"))
        sc.addWidget(
            make_label("Select a session and choose Resume, or double-click it.", "caption")
        )
        sh.addLayout(sc, 1)
        shw = QWidget()
        shw.setLayout(sh)
        self.content_layout.addWidget(shw)

        self.sessions_card = Card(padding=0)
        self.session_table = QTableWidget(0, 5)
        self.session_table.setHorizontalHeaderLabels(
            ["SESSION", "SOURCE", "CANDIDATES", "DATE", "STATUS"]
        )
        self.session_table.verticalHeader().setVisible(False)
        self.session_table.setShowGrid(False)
        self.session_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.session_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.session_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.session_table.setAlternatingRowColors(False)
        self.session_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.session_table.verticalHeader().setDefaultSectionSize(48)
        hh = self.session_table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hh.setHighlightSections(False)
        self.session_table.itemDoubleClicked.connect(lambda _i: self._on_resume_clicked())
        self.sessions_card.body.addWidget(self.session_table)
        self.sessions_empty = EmptyState(
            "history",
            "No sessions yet",
            "Scans you run appear here so you can resume them or open their reports.",
        )
        self.sessions_card.body.addWidget(self.sessions_empty)
        self.content_layout.addWidget(self.sessions_card)
        self.content_layout.addStretch(1)

    _action_card_buttons: list[Button]

    def _action_card(
        self, icon: str, tone: str, title: str, text: str, btn_text: str, variant: str, handler: Any
    ) -> Card:
        if not hasattr(self, "_action_card_buttons"):
            self._action_card_buttons = []
        card = Card(tone=tone, padding=20)
        top = QHBoxLayout()
        top.addWidget(IconBadge(icon, tone if tone != "neutral" else "text2", 40))
        top.addStretch(1)
        card.body.addLayout(top)
        card.body.addWidget(make_label(title, "h2"))
        card.body.addWidget(make_label(text, "body", wrap=True))
        card.body.addStretch(1)
        btn = Button(btn_text, variant)
        if handler:
            btn.clicked.connect(lambda _c=False: handler())
        card.body.addWidget(btn)
        self._action_card_buttons.append(btn)
        return card

    # ----------------------------------------------------------------- layout
    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        w = self.width()
        cols = 4 if w >= 1020 else 2
        if cols != self._cols:
            self._cols = cols
            _reflow(self.actions_grid, self._action_cards, cols)
            _reflow(self.devices_grid, self._device_widgets, 3 if w >= 1020 else 2)

    # ---------------------------------------------------------------- devices
    def _clear_devices(self) -> None:
        for w in self._device_widgets:
            self.devices_grid.removeWidget(w)
            w.hide()
            w.deleteLater()
        self._device_widgets = []

    def refresh_devices(self) -> None:
        """Enumerate devices in the background and show skeletons while waiting."""
        self._clear_devices()
        self.refresh_btn.setEnabled(False)
        self._device_widgets = [Skeleton(132) for _ in range(3)]
        _reflow(self.devices_grid, self._device_widgets, 3 if self.width() >= 1020 else 2)
        run_async(self, self._enumerator.enumerate_devices, self._on_devices)

    def _on_devices(self, devices: Any, error: Exception | None) -> None:
        self._clear_devices()
        self.refresh_btn.setEnabled(True)
        if error is not None:
            logger.warning("Device enumeration failed: %s", error)
            devices = []
        widgets: list[QWidget] = []
        for dev in list(devices)[:12]:
            widgets.append(self._device_card(describe(dev)))
        if not widgets:
            empty = Card(padding=8)
            es = EmptyState(
                "drive",
                "No storage devices found",
                "Plug in a USB drive or SD card, then press Refresh. You can also scan a "
                "disk image "
                "file from Select media.",
            )
            btn = Button("Open Select media", "secondary", "arrow-right")
            btn.clicked.connect(lambda _c=False: self.start_recovery_requested.emit())
            es.action_row.addWidget(btn)
            empty.body.addWidget(es)
            widgets.append(empty)
            self._device_widgets = widgets
            self.devices_grid.addWidget(empty, 0, 0, 1, 3)
            return
        self._device_widgets = widgets
        _reflow(self.devices_grid, widgets, 3 if self.width() >= 1020 else 2)

    def _device_card(self, row: DeviceRow) -> Card:
        card = Card(interactive=True, padding=18)
        card.setAccessibleName(f"Storage device {row.name}")
        top = QHBoxLayout()
        top.setSpacing(12)
        top.addWidget(IconBadge("sdcard" if "sd" in row.bus.lower() else "drive", "primary", 40))
        col = QVBoxLayout()
        col.setSpacing(1)
        col.addWidget(ElidedLabel(row.name, "h3"))
        col.addWidget(ElidedLabel(row.path, "caption"))
        top.addLayout(col, 1)
        top.addWidget(Badge(row.status, row.tone, dot=True), 0, Qt.AlignmentFlag.AlignTop)
        card.body.addLayout(top)
        facts = make_label(f"{row.capacity}  ·  {row.bus}  ·  {row.kind}", "body", wrap=True)
        card.body.addWidget(facts)
        card.body.addWidget(ElidedLabel(f"Filesystem: {row.filesystems}", "caption"))
        if row.note:
            card.body.addWidget(make_label(row.note, "caption", wrap=True))
        device_path = row.path
        card.clicked.connect(lambda p=device_path: self._on_device_card_clicked(p))
        return card

    def _on_device_card_clicked(self, device_path: str) -> None:
        self.device_clicked.emit(device_path)
        self.start_recovery_requested.emit()

    # --------------------------------------------------------------- sessions
    def refresh_sessions(self) -> None:
        """Reload historical sessions from the persistent database."""
        sessions = self.session_service.list_sessions()
        self.session_table.setRowCount(len(sessions))
        for row, s in enumerate(sessions):
            self.session_table.setItem(row, 0, QTableWidgetItem(s.session_id))
            self.session_table.setItem(row, 1, QTableWidgetItem(s.name or s.source_path))
            cands = self.session_service.candidate_repo.get_by_session(s.session_id)
            total = sum(c.size_bytes for c in cands)
            text = f"{len(cands):,} ({format_size(total)})" if cands else "0"
            self.session_table.setItem(row, 2, QTableWidgetItem(text))
            when = datetime.datetime.fromtimestamp(s.created_at).strftime("%b %d, %Y  %H:%M")
            self.session_table.setItem(row, 3, QTableWidgetItem(when))
            self.session_table.setItem(row, 4, QTableWidgetItem(s.status.capitalize()))
            holder = QWidget()
            lay = QHBoxLayout(holder)
            lay.setContentsMargins(8, 0, 8, 0)
            lay.addWidget(
                Badge(s.status.capitalize(), _STATUS_TONE.get(s.status, "neutral"), dot=True)
            )
            self.session_table.setCellWidget(row, 4, holder)
        has = len(sessions) > 0
        self.session_table.setVisible(has)
        self.sessions_empty.setVisible(not has)
        self.resume_btn.setEnabled(has)
        if has:
            self.session_table.setFixedHeight(
                self.session_table.horizontalHeader().height() + 48 * min(len(sessions), 6) + 6
            )

    def _on_resume_clicked(self) -> None:
        selected = self.session_table.selectedItems()
        if selected:
            cell = self.session_table.item(selected[0].row(), 0)
            if cell is not None:
                self.resume_session_requested.emit(cell.text())
                return
        sessions = self.session_service.list_sessions()
        if sessions:
            self.resume_session_requested.emit(sessions[0].session_id)
        else:
            self.start_recovery_requested.emit()
