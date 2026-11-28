"""Source selection: physical devices, disk image files and recent sources, with honest triage."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSettings, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from recoverx.domain.enums import DeviceTriageStatus
from recoverx.domain.session import DeviceTriageResult
from recoverx.infrastructure.storage.base import (
    DeviceAccessDeniedError,
    ReadOnlyBlockDevice,
)
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.win32.discovery import (
    DiscoveredWindowsDevice,
    WindowsDeviceEnumerator,
)
from recoverx.infrastructure.storage.win32.helper.client import (
    NamedPipeClient,
    WindowsElevatedDeviceReader,
    launch_elevated_helper,
    new_session_pipe_params,
)
from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader
from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver
from recoverx.presentation.async_util import run_async
from recoverx.presentation.device_view import DeviceRow, describe, format_size
from recoverx.presentation.pages.base import Page
from recoverx.presentation.widgets.core import (
    Badge,
    Banner,
    Button,
    Card,
    ElidedLabel,
    EmptyState,
    IconBadge,
    IconView,
    KeyValueGrid,
    Segmented,
    Skeleton,
    make_label,
)
from recoverx.services.device_triage_service import DeviceTriageService

logger = logging.getLogger(__name__)

_TRIAGE_TONE = {
    DeviceTriageStatus.SUPPORTED_FILESYSTEM: ("ok", "shield"),
    DeviceTriageStatus.READABLE_WITH_ERRORS: ("warn", "alert"),
    DeviceTriageStatus.DAMAGED_PARTITION_TABLE: ("warn", "alert"),
    DeviceTriageStatus.UNRECOGNIZED_FILESYSTEM: ("warn", "info"),
    DeviceTriageStatus.ENCRYPTED_VOLUME: ("bad", "lock"),
}
_MAX_RECENT = 8


def _recent_paths(settings: QSettings | None) -> list[str]:
    """Return saved recent image paths (empty when settings are unavailable)."""
    if settings is None:
        return []
    value = settings.value("recent_images", [])
    if isinstance(value, str):
        return [value]
    return [str(p) for p in value] if isinstance(value, list) else []


def _settings() -> QSettings | None:
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    return QSettings("RecoverX", "RecoverX")


class DeviceSelectionPage(Page):
    """Pick a source, run a read-only health check and continue to scan options."""

    device_selected = Signal(str, object)  # path, reader

    def __init__(self, triage_service: DeviceTriageService, parent: Any = None) -> None:
        super().__init__(
            "Select storage media",
            "Choose a physical device or a disk image file. RecoverX only ever reads from it.",
            "Device Selection Page",
            "Page for selecting and triaging removable storage media or raw disk images",
            parent,
        )
        self.triage_service = triage_service
        self.current_reader: ReadOnlyBlockDevice | None = None
        self.current_path: str = ""
        self.discovered_devices: list[DiscoveredWindowsDevice] = []
        self._rows: list[DeviceRow] = []
        self._cards: list[Card] = []
        self._picked: DeviceRow | None = None
        self._pending_device_path: str | None = None
        self._enumerator = WindowsDeviceEnumerator()
        self.setAcceptDrops(True)
        self._build()
        self.refresh_device_list()

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        self.refresh_btn = Button("Refresh", "secondary", "refresh", compact=True)
        self.refresh_btn.clicked.connect(self.refresh_device_list)
        self.header.action_row.addWidget(self.refresh_btn)

        self.tab_bar = Segmented(["Physical devices", "Disk image file", "Recent"])
        self.tab_bar.current_changed.connect(self._on_tab)
        self.content_layout.addWidget(self.tab_bar, 0, Qt.AlignmentFlag.AlignLeft)

        body = QHBoxLayout()
        body.setSpacing(20)
        self.tab_stack = QStackedWidget()
        self.tab_stack.addWidget(self._build_physical_tab())
        self.tab_stack.addWidget(self._build_image_tab())
        self.tab_stack.addWidget(self._build_recent_tab())
        body.addWidget(self.tab_stack, 3)
        body.addWidget(self._build_info_panel(), 2, Qt.AlignmentFlag.AlignTop)
        host = QWidget()
        host.setLayout(body)
        self.content_layout.addWidget(host)
        self.content_layout.addStretch(1)

        foot = self.add_footer()
        foot.row.addWidget(IconView("lock", "ok", 18))
        foot.row.addWidget(make_label("Read-only: the source device is never modified.", "body"), 1)
        self.check_btn = Button("Check device", "secondary", "shield")
        self.check_btn.setEnabled(False)
        self.check_btn.clicked.connect(self._on_check)
        self.confirm_btn = Button("Continue to scan options", "primary", "arrow-right")
        self.confirm_btn.setEnabled(False)
        self.confirm_btn.clicked.connect(self._on_confirm)
        foot.row.addWidget(self.check_btn)
        foot.row.addWidget(self.confirm_btn)

    def _build_physical_tab(self) -> QWidget:
        w = QWidget()
        self.physical_col = QVBoxLayout(w)
        self.physical_col.setContentsMargins(0, 0, 0, 0)
        self.physical_col.setSpacing(12)
        self.physical_col.addStretch(1)
        return w

    def _build_image_tab(self) -> QWidget:
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 0, 0, 0)
        card = Card(tone="primary", padding=28)
        es = EmptyState(
            "image-file",
            "Choose a disk image file",
            "Drop a .img, .raw, .bin, .dd, .vhd or .e01 file here, or browse for one. "
            "Working from an image is the safest way to recover from a failing drive.",
        )
        browse = Button("Browse for image…", "primary", "folder-open")
        browse.clicked.connect(self._open_file_dialog)
        es.action_row.addWidget(browse)
        card.body.addWidget(es)
        self.path_display = ElidedLabel("No image selected", "mono")
        self.path_display.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        card.body.addWidget(self.path_display)
        col.addWidget(card)
        col.addStretch(1)
        return w

    def _build_recent_tab(self) -> QWidget:
        w = QWidget()
        self.recent_col = QVBoxLayout(w)
        self.recent_col.setContentsMargins(0, 0, 0, 0)
        self.recent_col.setSpacing(10)
        self._render_recent()
        return w

    def _build_info_panel(self) -> Card:
        card = Card(padding=22)
        card.setMinimumWidth(320)
        card.body.setSpacing(16)
        card.body.addWidget(make_label("Source details", "h2"))
        self.info_empty = EmptyState(
            "drive",
            "Nothing selected",
            "Pick a device or image to see its details and health check here.",
        )
        card.body.addWidget(self.info_empty)
        self.info_box = QWidget()
        box = QVBoxLayout(self.info_box)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(16)
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(IconBadge("drive", "primary", 44))
        names = QVBoxLayout()
        names.setSpacing(0)
        self.vendor_lbl = ElidedLabel("", "h3")
        self.kind_lbl = ElidedLabel("", "caption")
        names.addWidget(self.vendor_lbl)
        names.addWidget(self.kind_lbl)
        head.addLayout(names, 1)
        box.addLayout(head)
        self.banner = Banner("primary", "info")
        box.addWidget(self.banner)
        grid = KeyValueGrid(2)
        self.capacity_lbl = grid.add("Capacity")
        self.sector_lbl = grid.add("Sector size")
        self.bus_lbl = grid.add("Bus")
        self.serial_lbl = grid.add("Serial number")
        self.filesystem_lbl = grid.add("Filesystem")
        self.status_lbl = grid.add("State")
        self.triage_status_lbl = grid.add("Health check")
        self.hash_lbl = grid.add("Sector 0 SHA-256", mono=True)
        box.addWidget(grid)
        wrap_row = QHBoxLayout()
        wrap_row.setSpacing(10)
        self.wraparound_btn = Button("Check wraparound", "secondary", "scan", compact=True)
        self.wraparound_btn.setAccessibleName("Check capacity wraparound button")
        self.wraparound_btn.setEnabled(False)
        self.wraparound_btn.clicked.connect(self._on_check_wraparound)
        wrap_row.addWidget(self.wraparound_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.wraparound_status_lbl = make_label("", "caption", wrap=True, selectable=True)
        self.wraparound_status_lbl.setAccessibleName("Wraparound check result")
        self.wraparound_status_lbl.hide()
        wrap_row.addWidget(self.wraparound_status_lbl, 1)
        box.addLayout(wrap_row)
        card.body.addWidget(self.info_box)
        self.info_box.hide()
        card.body.addStretch(1)
        return card

    # ------------------------------------------------------------- navigation
    def _on_tab(self, index: int) -> None:
        self.tab_stack.setCurrentIndex(index)

    def set_tab(self, index: int) -> None:
        """Switch tab programmatically."""
        self.tab_bar.set_current(index)

    # ------------------------------------------------------------ drag & drop
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        for url in event.mimeData().urls():
            if url.isLocalFile():
                self.load_image(url.toLocalFile())
                break

    # ---------------------------------------------------------- device listing
    def refresh_device_list(self) -> None:
        """Enumerate devices in the background."""
        self._clear_cards()
        self.refresh_btn.setEnabled(False)
        for _ in range(2):
            sk = Skeleton(116)
            self._cards.append(sk)  # type: ignore[arg-type]
            self.physical_col.insertWidget(self.physical_col.count() - 1, sk)
        run_async(self, self._enumerator.enumerate_devices, self._on_devices)

    def _clear_cards(self) -> None:
        for c in self._cards:
            self.physical_col.removeWidget(c)
            c.hide()
            c.deleteLater()
        self._cards = []

    def _on_devices(self, devices: Any, error: Exception | None) -> None:
        self._clear_cards()
        self.refresh_btn.setEnabled(True)
        if error is not None:
            logger.warning("Device enumeration failed: %s", error)
            devices = []
        self.discovered_devices = list(devices)
        self._rows = [describe(d) for d in self.discovered_devices]
        if not self._rows:
            card = Card(padding=8)
            card.body.addWidget(
                EmptyState(
                    "drive",
                    "No storage devices found",
                    "Plug in a USB drive or SD card and press Refresh, or use the Disk "
                    "image file tab.",
                )
            )
            self._cards.append(card)
            self.physical_col.insertWidget(0, card)
            return
        for i, row in enumerate(self._rows):
            card = self._device_card(row, i)
            self._cards.append(card)
            self.physical_col.insertWidget(self.physical_col.count() - 1, card)
        if self._pending_device_path is not None:
            pending = self._pending_device_path
            self._pending_device_path = None
            self.select_device_by_path(pending)

    def select_device_by_path(self, device_path: str) -> bool:
        """Select a discovered physical device matching ``device_path`` if available."""
        self.set_tab(0)
        self.tab_stack.setCurrentIndex(0)
        for i, row in enumerate(self._rows):
            if row.path == device_path:
                self._on_pick(i)
                return True
        self._pending_device_path = device_path
        return False

    def _device_card(self, row: DeviceRow, index: int) -> Card:
        card = Card(interactive=True, padding=18)
        card.setAccessibleName(f"Select {row.name}")
        top = QHBoxLayout()
        top.setSpacing(14)
        top.addWidget(IconBadge("sdcard" if "sd" in row.bus.lower() else "drive", "primary", 44))
        col = QVBoxLayout()
        col.setSpacing(1)
        col.addWidget(ElidedLabel(row.name, "h3"))
        col.addWidget(ElidedLabel(row.path, "caption"))
        top.addLayout(col, 1)
        top.addWidget(Badge(row.status, row.tone, dot=True), 0, Qt.AlignmentFlag.AlignTop)
        card.body.addLayout(top)
        card.body.addWidget(
            make_label(f"{row.capacity}  ·  {row.bus}  ·  {row.kind}", "body", wrap=True)
        )
        if row.note:
            card.body.addWidget(make_label(row.note, "caption", wrap=True))
        card.clicked.connect(lambda i=index: self._on_pick(i))
        return card

    def _on_pick(self, index: int) -> None:
        row = self._rows[index]
        self._picked = row
        for i, c in enumerate(c for c in self._cards if isinstance(c, Card)):
            c.set_selected(i == index)
        self.confirm_btn.setEnabled(False)
        self.check_btn.setEnabled(row.selectable)
        self.wraparound_btn.setEnabled(False)
        self.wraparound_status_lbl.setText("")
        self.wraparound_status_lbl.hide()
        self._show_info(
            row.name,
            row.kind,
            row.capacity,
            "Not read yet",
            row.bus,
            "Not read yet",
            row.filesystems,
            row.status,
            "Not checked yet",
            "",
            None,
        )
        if row.selectable:
            self.banner.set_content(
                "Not checked yet",
                "Press Check device. RecoverX opens it read-only and runs a quick health check."
                + (
                    " Windows will ask for administrator permission."
                    if row.status == "Needs administrator"
                    else ""
                ),
                "primary",
                "info",
            )
        else:
            self.banner.set_content(row.status, row.note, "bad", "alert")

    # ------------------------------------------------------------- info panel
    def _show_info(
        self,
        name: str,
        kind: str,
        capacity: str,
        sector: str,
        bus: str,
        serial: str,
        filesystem: str,
        state: str,
        health: str,
        sector0: str,
        triage: DeviceTriageResult | None,
    ) -> None:
        self.info_empty.hide()
        self.info_box.show()
        self.vendor_lbl.setText(name)
        self.kind_lbl.setText(kind)
        self.capacity_lbl.setText(capacity)
        self.sector_lbl.setText(sector)
        self.bus_lbl.setText(bus)
        self.serial_lbl.setText(serial)
        self.filesystem_lbl.setText(filesystem)
        self.status_lbl.setText(state)
        self.triage_status_lbl.setText(health)
        self.hash_lbl.setText(f"{sector0[:24]}…" if sector0 else "—")
        role = "value"
        if triage is not None:
            tone = _TRIAGE_TONE.get(triage.status, ("bad", "alert"))[0]
            role = {"ok": "ok", "warn": "warn", "bad": "bad"}.get(tone, "value")
        self.triage_status_lbl.setProperty("role", role)
        self.triage_status_lbl.style().unpolish(self.triage_status_lbl)
        self.triage_status_lbl.style().polish(self.triage_status_lbl)

    def _apply_identity_and_triage(
        self,
        reader: ReadOnlyBlockDevice,
        triage: DeviceTriageResult,
        name: str,
        kind: str,
        bus: str,
        fs_hint: str,
    ) -> None:
        ident = reader.identity
        self._show_info(
            name,
            kind,
            f"{format_size(ident.capacity_bytes)} ({ident.capacity_bytes:,} bytes)",
            f"{ident.logical_sector_size} B logical / {ident.physical_sector_size} B physical",
            bus,
            ident.serial or "Not available",
            fs_hint,
            "Opened read-only",
            triage.status.value,
            ident.sector0_hash,
            triage,
        )
        tone, icon = _TRIAGE_TONE.get(triage.status, ("bad", "alert"))
        if not triage.can_scan:
            tone, icon = "bad", "alert"
        message = triage.explanation
        if triage.recommended_action:
            message = (
                f"{message}\n{triage.recommended_action}" if message else triage.recommended_action
            )
        self.banner.set_content(triage.status.value, message, tone, icon)
        self.confirm_btn.setEnabled(triage.can_scan)
        self.wraparound_btn.setEnabled(not reader.is_closed and reader.size_bytes > 0)
        self.wraparound_status_lbl.setText("")
        self.wraparound_status_lbl.hide()

    def _on_check_wraparound(self) -> None:
        reader = self.current_reader
        if reader is None or reader.is_closed:
            return
        self.wraparound_btn.setEnabled(False)
        self.wraparound_status_lbl.setProperty("role", "caption")
        self.wraparound_status_lbl.style().unpolish(self.wraparound_status_lbl)
        self.wraparound_status_lbl.style().polish(self.wraparound_status_lbl)
        self.wraparound_status_lbl.setText("Checking address wraparound (read-only)…")
        self.wraparound_status_lbl.show()
        run_async(
            self,
            lambda: self.triage_service.detect_capacity_wraparound(reader),
            lambda res, err: self._on_wraparound_checked(reader, res, err),
        )

    def _on_wraparound_checked(
        self, reader: ReadOnlyBlockDevice, result: Any, error: Exception | None
    ) -> None:
        if self.current_reader is not reader:
            return
        self.wraparound_btn.setEnabled(not reader.is_closed and reader.size_bytes > 0)
        if error is not None or result is None:
            role = "bad"
            text = f"Wraparound check failed: {error}" if error else "Wraparound check failed."
        else:
            suspected, detail = result
            role = "warn" if suspected else "ok"
            text = str(detail)
        self.wraparound_status_lbl.setProperty("role", role)
        self.wraparound_status_lbl.style().unpolish(self.wraparound_status_lbl)
        self.wraparound_status_lbl.style().polish(self.wraparound_status_lbl)
        self.wraparound_status_lbl.setText(text)
        self.wraparound_status_lbl.show()

    # ------------------------------------------------------------- disk image
    def _open_file_dialog(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Disk Image File",
            "",
            "Disk Images (*.img *.raw *.bin *.dd *.vhd *.e01);;All Files (*.*)",
        )
        if file_path:
            self.load_image(file_path)

    def load_image(self, file_path: str) -> None:
        """Load and triage a disk image file."""
        path = Path(file_path)
        if not path.exists():
            return
        if self.current_reader is not None:
            self.current_reader.close()
            self.current_reader = None
        try:
            reader = DiskImageReader(path)
            self.current_reader = reader
            self.current_path = str(path)
            self.path_display.setText(str(path))
            ident = reader.identity
            name = f"{ident.vendor} {ident.product}".strip() or path.name
            triage = self.triage_service.triage_device(reader)
            fs = (
                "Supported filesystem"
                if triage.status == DeviceTriageStatus.SUPPORTED_FILESYSTEM
                else "Not recognised"
            )
            self._apply_identity_and_triage(
                reader, triage, name, "Disk image file", "Disk image", fs
            )
            self._remember_recent(str(path))
            self.tab_bar.set_current(1, emit=False)
            self.tab_stack.setCurrentIndex(1)
        except Exception as exc:
            logger.exception("Failed to open disk image: %s", exc)
            self.confirm_btn.setEnabled(False)
            self._show_info(
                path.name,
                "Disk image file",
                "—",
                "—",
                "Disk image",
                "—",
                "—",
                "Could not open",
                "Error opening image",
                "",
                None,
            )
            self.triage_status_lbl.setText("Error opening image")
            self.banner.set_content("Could not open this image", str(exc), "bad", "alert")

    # ------------------------------------------------------------ recent list
    def _remember_recent(self, path: str) -> None:
        s = _settings()
        if s is None:
            return
        items = [p for p in _recent_paths(s) if p != path]
        s.setValue("recent_images", [path, *items][:_MAX_RECENT])
        self._render_recent()

    def _render_recent(self) -> None:
        while self.recent_col.count():
            item = self.recent_col.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.deleteLater()
        s = _settings()
        paths = [p for p in _recent_paths(s) if Path(p).exists()]
        if not paths:
            card = Card(padding=8)
            card.body.addWidget(
                EmptyState(
                    "history",
                    "No recent sources",
                    "Disk images you open appear here for quick access.",
                )
            )
            self.recent_col.addWidget(card)
        for p in paths:
            card = Card(interactive=True, padding=16)
            row = QHBoxLayout()
            row.addWidget(IconBadge("image-file", "primary", 38))
            col = QVBoxLayout()
            col.setSpacing(0)
            col.addWidget(ElidedLabel(Path(p).name, "h3"))
            col.addWidget(ElidedLabel(p, "caption"))
            row.addLayout(col, 1)
            card.body.addLayout(row)
            card.clicked.connect(lambda p=p: self.load_image(p))
            self.recent_col.addWidget(card)
        self.recent_col.addStretch(1)

    # --------------------------------------------------------- physical device
    def _open_physical(
        self, dev: DiscoveredWindowsDevice, allow_fixed: bool = False
    ) -> tuple[ReadOnlyBlockDevice, DeviceTriageResult]:
        resolver = WindowsVolumeIdentityResolver()
        resolver.validate_source_disk_safety(
            disk_number=dev.physical_disk_number,
            is_removable=dev.is_removable,
            allow_fixed=allow_fixed,
        )
        reader: ReadOnlyBlockDevice
        try:
            reader = WindowsRawDeviceReader(
                device_path=dev.device_path, physical_disk_number=dev.physical_disk_number
            )
        except DeviceAccessDeniedError:
            pipe_name, secret, client_pid, client_sid = new_session_pipe_params()
            client = NamedPipeClient(pipe_name, session_secret=secret)
            proc_handle = launch_elevated_helper(
                pipe_name,
                session_secret=secret,
                client_pid=client_pid,
                client_sid=client_sid,
            )
            client.connect_with_retry(timeout_ms=5000)
            reader = WindowsElevatedDeviceReader(
                pipe_client=client,
                device_path=dev.device_path,
                physical_disk_number=dev.physical_disk_number,
                expected_identity=dev.to_storage_device().identity,
                allow_fixed=allow_fixed,
                owns_client=True,
                helper_process_handle=proc_handle,
            )
        try:
            resolver.validate_source_disk_safety(
                disk_number=reader.device_info.physical_disk_number,
                is_removable=reader.device_info.is_removable,
                allow_fixed=allow_fixed,
            )
        except Exception:
            reader.close()
            raise
        return reader, self.triage_service.triage_device(reader)

    def _on_check(self) -> None:
        if self._picked is None:
            return
        row = self._picked
        allow_fixed = False
        if row.device.is_removable is False or row.device.is_removable is None:
            expected_label = f"PhysicalDrive{row.device.physical_disk_number}"
            kind_desc = (
                "is a fixed disk"
                if row.device.is_removable is False
                else "has unknown removability (Windows did not report RemovableMedia)"
            )
            typed, ok = QInputDialog.getText(
                self,
                "Confirm Fixed / Unverified Disk Selection",
                f"'{row.name}' ({expected_label}) {kind_desc}.\n"
                f"Type {expected_label} to confirm read-only inspection:",
            )
            if not ok or typed.strip().lower() != expected_label.lower():
                self.banner.set_content(
                    "Disk inspection cancelled",
                    f"Confirmation text did not match {expected_label}.",
                    "warn",
                    "alert",
                )
                return
            allow_fixed = True
        self.check_btn.setEnabled(False)
        self.banner.set_content(
            "Checking device…", "Opening read-only and reading the first sectors.", "accent", "scan"
        )
        run_async(
            self,
            lambda: self._open_physical(row.device, allow_fixed=allow_fixed),
            lambda r, e: self._on_checked(row, r, e),
        )

    def _on_checked(self, row: DeviceRow, result: Any, error: Exception | None) -> None:
        self.check_btn.setEnabled(True)
        if error is not None or result is None:
            logger.error("Failed to open physical device: %s", error)
            self.confirm_btn.setEnabled(False)
            self.triage_status_lbl.setText("Could not open device")
            self.banner.set_content(
                "Could not open this device",
                f"{error}" if error else "The device could not be read.",
                "bad",
                "alert",
            )
            return
        reader, triage = result
        if self.current_reader is not None and self.current_reader is not reader:
            self.current_reader.close()
        self.current_reader = reader
        self.current_path = row.path
        fs = row.filesystems if row.filesystems != "Unknown" else "Not reported by Windows"
        self._apply_identity_and_triage(reader, triage, row.name, row.kind, row.bus, fs)

    def load_physical_device(self, dev: DiscoveredWindowsDevice, allow_fixed: bool = False) -> None:
        """Open and triage a discovered physical storage device (synchronous)."""
        row = describe(dev)
        try:
            reader, triage = self._open_physical(dev, allow_fixed=allow_fixed)
        except Exception as exc:
            self._on_checked(row, None, exc)
            return
        self._on_checked(row, (reader, triage), None)

    def _on_confirm(self) -> None:
        if self.current_reader is not None and self.current_path:
            self.device_selected.emit(self.current_path, self.current_reader)
