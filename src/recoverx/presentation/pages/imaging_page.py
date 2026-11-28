"""Disk imaging page: multi-pass raw image acquisition with bad-sector mapping."""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QVBoxLayout,
)

from recoverx.domain.imaging import ImagingConfig, ImagingProgress, ImagingResult
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import (
    DestinationOnSourceError,
    VolumeIdentityResolver,
)
from recoverx.presentation.device_view import format_size
from recoverx.presentation.pages.base import Page
from recoverx.presentation.widgets.core import (
    Badge,
    Banner,
    Button,
    Card,
    ElidedLabel,
    IconBadge,
    IconView,
    KeyValueGrid,
    SmoothProgress,
    make_label,
)
from recoverx.presentation.widgets.toggle_switch import ToggleSwitch
from recoverx.presentation.workers import ImagingWorker
from recoverx.services.destination_validator import check_destination_capacity
from recoverx.services.disk_imaging_service import DiskImagingService

logger = logging.getLogger(__name__)

_BLOCK_SIZE_OPTIONS: tuple[tuple[str, int], ...] = (
    ("64 KiB", 64 * 1024),
    ("256 KiB", 256 * 1024),
    ("1 MiB", 1024 * 1024),
)

_PHASE_LABELS: dict[str, tuple[str, str]] = {
    "copy": ("Pass 1: Copy (large blocks)", "primary"),
    "trim": ("Pass 2: Trim (locating bad-sector boundaries)", "warn"),
    "scrape": ("Pass 3: Scrape (single-sector retries)", "warn"),
    "checkpoint": ("Saving checkpoint map", "accent"),
    "completed": ("Imaging finished", "ok"),
    "cancelled": ("Imaging cancelled", "warn"),
}


class DiskImagingPage(Page):
    """Acquire a multi-pass raw disk image with bad-sector mapping and checkpoints."""

    select_source_requested = Signal()
    scan_image_requested = Signal(str)  # acquired image path

    def __init__(
        self,
        resolver: VolumeIdentityResolver,
        imaging_service: DiskImagingService | None = None,
        parent: Any = None,
    ) -> None:
        super().__init__(
            "Disk imaging",
            "Copy a failing or sensitive source to a raw .img file with bad-sector mapping "
            "before scanning.",
            "Disk Imaging Page",
            "Multi-pass read-only disk imaging with destination safety validation and live "
            "bad-sector telemetry",
            parent,
        )
        self.resolver = resolver
        self.imaging_service = imaging_service or DiskImagingService(resolver)
        self.source_device: ReadOnlyBlockDevice | None = None
        self.source_path: str = ""
        self._owns_source_device = False
        self.active_worker: ImagingWorker | None = None
        self.last_result: ImagingResult | None = None
        self._build()
        self._validate_inputs()

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        self.header.action_row.addWidget(Badge("Multi-pass read-only", "ok", dot=True))

        # Source card
        src_card = Card(padding=20)
        src_card.body.setSpacing(12)
        src_head = QHBoxLayout()
        src_head.setSpacing(12)
        src_head.addWidget(IconBadge("drive", "primary", 40))
        src_col = QVBoxLayout()
        src_col.setSpacing(2)
        src_col.addWidget(make_label("SOURCE TO IMAGE", "eyebrow"))
        self.source_lbl = ElidedLabel("No source selected", "h3")
        self.source_lbl.setAccessibleName("Imaging source summary")
        self.source_detail_lbl = make_label(
            "Select a physical device in Select media, or browse a raw, VHD, or E01 image.",
            "caption",
            wrap=True,
        )
        src_col.addWidget(self.source_lbl)
        src_col.addWidget(self.source_detail_lbl)
        src_head.addLayout(src_col, 1)

        self.pick_device_btn = Button("Select media…", "secondary", "drive", compact=True)
        self.pick_device_btn.clicked.connect(self.select_source_requested.emit)
        self.browse_source_btn = Button("Browse image…", "secondary", "folder-open", compact=True)
        self.browse_source_btn.clicked.connect(self._browse_source_image)
        src_head.addWidget(self.pick_device_btn, 0, Qt.AlignmentFlag.AlignTop)
        src_head.addWidget(self.browse_source_btn, 0, Qt.AlignmentFlag.AlignTop)
        src_card.body.addLayout(src_head)
        self.content_layout.addWidget(src_card)

        # Destination card
        dst_card = Card(padding=20)
        dst_card.body.setSpacing(12)
        dst_card.body.addWidget(make_label("Destination image file (.img)", "h2"))
        dst_card.body.addWidget(
            make_label(
                "Choose a separate physical disk with sufficient free space. "
                "FAT32 destinations refuse images larger than 4 GiB.",
                "caption",
                wrap=True,
            )
        )
        dst_row = QHBoxLayout()
        dst_row.setSpacing(10)
        self.dest_edit = QLineEdit()
        self.dest_edit.setAccessibleName("Destination image path input")
        self.dest_edit.setPlaceholderText("Choose output .img path on a separate disk…")
        self.dest_edit.textChanged.connect(self._on_dest_changed)
        dst_row.addWidget(self.dest_edit, 1)
        self.browse_dest_btn = Button("Browse…", "secondary", "folder-open")
        self.browse_dest_btn.setAccessibleName("Browse destination image path button")
        self.browse_dest_btn.clicked.connect(self._browse_destination)
        dst_row.addWidget(self.browse_dest_btn)
        dst_card.body.addLayout(dst_row)

        self.dest_banner = Banner("primary", "info")
        self.dest_banner.set_content(
            "Destination check",
            "Select a source and destination .img path to verify disk separation and capacity.",
            "primary",
            "info",
        )
        dst_card.body.addWidget(self.dest_banner)
        self.content_layout.addWidget(dst_card)

        # Configuration card
        cfg_card = Card(padding=20)
        cfg_card.body.setSpacing(14)
        cfg_card.body.addWidget(make_label("Imaging options", "h2"))

        bs_row = QHBoxLayout()
        bs_row.setSpacing(16)
        bs_col = QVBoxLayout()
        bs_col.setSpacing(2)
        bs_col.addWidget(make_label("Block size", "h3"))
        bs_col.addWidget(
            make_label(
                "Chunk size for Pass 1 (copy). Smaller blocks isolate bad areas faster.",
                "caption",
                wrap=True,
            )
        )
        bs_row.addLayout(bs_col, 1)
        self.block_size_combo = QComboBox()
        self.block_size_combo.setAccessibleName("Block size selector")
        for label, size_bytes in _BLOCK_SIZE_OPTIONS:
            self.block_size_combo.addItem(label, size_bytes)
        self.block_size_combo.setCurrentIndex(0)
        bs_row.addWidget(self.block_size_combo, 0, Qt.AlignmentFlag.AlignVCenter)
        cfg_card.body.addLayout(bs_row)

        self.resume_cb = ToggleSwitch()
        self.resume_cb.setAccessibleName("Resume from existing map toggle")
        self.resume_cb.setChecked(False)
        self.resume_cb.toggled.connect(lambda _c: self._validate_inputs())
        cfg_card.body.addLayout(
            self._option_row(
                self.resume_cb,
                "Resume from existing .map",
                "Continue an interrupted acquisition using its .map.json checkpoint.",
            )
        )

        self.skip_trim_cb = ToggleSwitch()
        self.skip_trim_cb.setAccessibleName("Skip trim pass toggle")
        self.skip_trim_cb.setChecked(False)
        cfg_card.body.addLayout(
            self._option_row(
                self.skip_trim_cb,
                "Skip trim pass",
                "Skips Pass 2 boundary narrowing around skipped areas.",
            )
        )

        self.skip_scrape_cb = ToggleSwitch()
        self.skip_scrape_cb.setAccessibleName("Skip scrape pass toggle")
        self.skip_scrape_cb.setChecked(False)
        cfg_card.body.addLayout(
            self._option_row(
                self.skip_scrape_cb,
                "Skip scrape pass",
                "Skips Pass 3 single-sector reads on remaining unreadable ranges.",
            )
        )
        self.content_layout.addWidget(cfg_card)

        # Live telemetry card
        prog_card = Card(padding=20)
        prog_card.body.setSpacing(14)
        prog_head = QHBoxLayout()
        prog_head.addWidget(make_label("Acquisition progress", "h2"))
        prog_head.addStretch(1)
        self.pass_badge = Badge("Idle", "neutral", dot=True)
        prog_head.addWidget(self.pass_badge)
        prog_card.body.addLayout(prog_head)

        self.phase_lbl = make_label("Ready to start imaging", "h3")
        prog_card.body.addWidget(self.phase_lbl)
        self.progress_bar = SmoothProgress()
        prog_card.body.addWidget(self.progress_bar)

        telemetry = KeyValueGrid(3)
        self.bytes_copied_lbl = telemetry.add("Bytes copied", "0 B / 0 B (0.0%)", mono=True)
        self.bad_sectors_lbl = telemetry.add("Bad sectors", "0", mono=True)
        self.elapsed_lbl = telemetry.add("Elapsed", "0.0 s", mono=True)
        self.sector_lbl = telemetry.add("Current position", "Sector 0", mono=True)
        self.map_path_lbl = telemetry.add("Map file (.map)", "—", mono=True)
        self.badsectors_path_lbl = telemetry.add(
            "Bad sectors log (.badsectors.json)", "—", mono=True
        )
        prog_card.body.addWidget(telemetry)

        self.result_banner = Banner("ok", "check")
        self.result_banner.setVisible(False)
        prog_card.body.addWidget(self.result_banner)
        self.content_layout.addWidget(prog_card)
        self.content_layout.addStretch(1)

        foot = self.add_footer()
        foot.row.addWidget(IconView("lock", "ok", 18))
        foot.row.addWidget(make_label("Source media is never modified during imaging.", "body"), 1)
        self.scan_result_btn = Button("Open acquired image", "secondary", "arrow-right")
        self.scan_result_btn.setVisible(False)
        self.scan_result_btn.clicked.connect(self._on_open_acquired_image)
        self.cancel_btn = Button("Cancel", "danger", "x")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.cancel_imaging)
        self.start_btn = Button("Start imaging", "primary", "play")
        self.start_btn.setEnabled(False)
        self.start_btn.clicked.connect(self.start_imaging)
        foot.row.addWidget(self.scan_result_btn)
        foot.row.addWidget(self.cancel_btn)
        foot.row.addWidget(self.start_btn)

    def _option_row(self, switch: ToggleSwitch, title: str, text: str) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(16)
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(make_label(title, "h3"))
        col.addWidget(make_label(text, "caption", wrap=True))
        row.addLayout(col, 1)
        row.addWidget(switch, 0, Qt.AlignmentFlag.AlignVCenter)
        return row

    # ----------------------------------------------------------------- source
    def set_source(
        self,
        path: str,
        device: ReadOnlyBlockDevice,
        *,
        owns_device: bool = False,
    ) -> None:
        """Bind a read-only source device or image to this imaging page."""
        if (
            self._owns_source_device
            and self.source_device is not None
            and self.source_device is not device
        ):
            with contextlib.suppress(Exception):
                self.source_device.close()
        self.source_device = device
        self.source_path = path
        self._owns_source_device = owns_device
        ident = device.identity
        name = f"{ident.vendor} {ident.product}".strip() or Path(path).name or path
        self.source_lbl.setText(f"{name} ({path})")
        self.source_detail_lbl.setText(
            f"Capacity: {format_size(device.size_bytes)} ({device.size_bytes:,} B)  ·  "
            f"Sector size: {device.logical_sector_size} B  ·  "
            f"ID: {ident.disk_identifier or 'N/A'}"
        )
        self._validate_inputs()

    def _browse_source_image(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Source Disk Image",
            "",
            "Disk Images (*.img *.raw *.bin *.dd *.vhd *.e01);;All Files (*.*)",
        )
        if not file_path:
            return
        try:
            reader = DiskImageReader(file_path)
        except Exception as exc:
            self.dest_banner.set_content(
                "Could not open source image",
                str(exc),
                "bad",
                "alert",
            )
            return
        self.set_source(file_path, reader, owns_device=True)

    def _browse_destination(self) -> None:
        suggested = "recovered_disk.img"
        if self.source_path:
            stem = Path(self.source_path).stem or "disk"
            suggested = f"{stem}_image.img"
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Raw Disk Image",
            suggested,
            "Raw Disk Images (*.img *.raw);;All Files (*.*)",
        )
        if file_path:
            self.dest_edit.setText(file_path)

    def _on_dest_changed(self, _text: str) -> None:
        self._update_sidecar_labels()
        self._validate_inputs()

    def _update_sidecar_labels(self) -> None:
        raw = self.dest_edit.text().strip()
        if not raw:
            self.map_path_lbl.setText("—")
            self.badsectors_path_lbl.setText("—")
            return
        dest = Path(raw)
        dd_map = dest.with_suffix(f"{dest.suffix}.map")
        bad_json = dest.with_suffix(f"{dest.suffix}.badsectors.json")
        self.map_path_lbl.setText(str(dd_map))
        self.badsectors_path_lbl.setText(str(bad_json))

    # ------------------------------------------------------------- validation
    def _validate_inputs(self) -> bool:
        """Validate source, destination separation, free space, and FAT32 4 GiB limits."""
        running = self.is_running()
        if self.source_device is None or self.source_device.is_closed:
            self.dest_banner.set_content(
                "Source required",
                "Select a physical device or disk image before choosing an output path.",
                "primary",
                "info",
            )
            self.start_btn.setEnabled(False)
            return False

        raw_dest = self.dest_edit.text().strip()
        if not raw_dest:
            self.dest_banner.set_content(
                "Destination check",
                "Choose a destination .img file path on a separate physical disk.",
                "primary",
                "info",
            )
            self.start_btn.setEnabled(False)
            return False

        dest_path = Path(raw_dest)
        if dest_path.exists() and dest_path.is_dir():
            self.dest_banner.set_content(
                "Invalid destination file",
                f"'{dest_path}' is a directory. Specify a .img file path.",
                "bad",
                "x",
            )
            self.start_btn.setEnabled(False)
            return False

        resolved_dest = dest_path.resolve()
        source_file_str = getattr(self.source_device.device_info, "source_path", "") or ""
        if source_file_str and not source_file_str.startswith("\\\\.\\"):
            with contextlib.suppress(OSError):
                if resolved_dest == Path(source_file_str).resolve():
                    self.dest_banner.set_content(
                        "Destination refused",
                        "Destination file cannot be the same file as the source disk image.",
                        "bad",
                        "x",
                    )
                    self.start_btn.setEnabled(False)
                    return False

        dest_dir = resolved_dest.parent
        try:
            self.resolver.verify_separation(
                self.source_device,
                dest_dir,
                role="destination image directory",
            )
        except DestinationOnSourceError as exc:
            self.dest_banner.set_content(
                "Destination refused",
                f"Refused: {exc}",
                "bad",
                "x",
            )
            self.start_btn.setEnabled(False)
            return False
        except Exception as exc:
            self.dest_banner.set_content(
                "Could not verify disk separation",
                f"Separation check error: {exc}",
                "bad",
                "alert",
            )
            self.start_btn.setEnabled(False)
            return False

        map_json = resolved_dest.with_suffix(f"{resolved_dest.suffix}.map.json")
        is_resuming = self.resume_cb.isChecked() and resolved_dest.exists() and map_json.exists()
        ok_cap, cap_err = check_destination_capacity(
            dest_dir,
            required_bytes=0 if is_resuming else self.source_device.size_bytes,
            max_single_file_bytes=self.source_device.size_bytes,
        )
        if not ok_cap:
            self.dest_banner.set_content(
                "Destination capacity / filesystem limit",
                cap_err or "Destination cannot store the image file.",
                "bad",
                "x",
            )
            self.start_btn.setEnabled(False)
            return False

        if self.resume_cb.isChecked() and not (resolved_dest.exists() and map_json.exists()):
            self.dest_banner.set_content(
                "Checkpoint not found — ready for new image",
                f"No existing checkpoint found at {map_json.name}; imaging will start from "
                "sector 0 on the verified separate volume.",
                "warn",
                "info",
            )
        else:
            mode_note = "Resuming from checkpoint" if is_resuming else "Ready to write"
            self.dest_banner.set_content(
                "Separate disk confirmed",
                f"Verified: Destination resides on a separate volume ({mode_note}).",
                "ok",
                "check",
            )

        self.start_btn.setEnabled(not running)
        return True

    def current_config(self) -> ImagingConfig:
        """Build an ImagingConfig from the current UI controls."""
        block_size = int(self.block_size_combo.currentData() or (64 * 1024))
        return ImagingConfig(
            block_size_bytes=block_size,
            enable_trim_pass=not self.skip_trim_cb.isChecked(),
            enable_scrape_pass=not self.skip_scrape_cb.isChecked(),
        )

    def is_running(self) -> bool:
        """Return True when an ImagingWorker is actively running."""
        return self.active_worker is not None and self.active_worker.isRunning()

    # -------------------------------------------------------------- execution
    def start_imaging(self) -> None:
        """Validate inputs and launch ImagingWorker in the background."""
        if self.is_running() or not self._validate_inputs() or self.source_device is None:
            return

        dest_path = Path(self.dest_edit.text().strip())
        cfg = self.current_config()
        resume = self.resume_cb.isChecked()

        self.last_result = None
        self.scan_result_btn.setVisible(False)
        self.result_banner.setVisible(False)
        self.progress_bar.setValue(0)
        self.progress_bar.set_active(True)
        self.pass_badge.set_badge("Running", "accent")
        self.phase_lbl.setText("Initializing image acquisition…")
        self.bytes_copied_lbl.setText(f"0 B / {format_size(self.source_device.size_bytes)} (0.0%)")
        self.bad_sectors_lbl.setText("0")
        self.elapsed_lbl.setText("0.0 s")
        self.sector_lbl.setText("Sector 0")
        self._set_controls_locked(True)

        worker = ImagingWorker(
            imaging_service=self.imaging_service,
            source_device=self.source_device,
            destination_image_path=dest_path,
            config=cfg,
            resume=resume,
            parent=self,
        )
        worker.progress_updated.connect(self.update_progress)
        worker.completed.connect(self._on_completed)
        worker.cancelled.connect(self._on_cancelled)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(self._on_worker_finished)
        worker.finished.connect(worker.deleteLater)
        self.active_worker = worker
        worker.start()

    def cancel_imaging(self) -> None:
        """Request cooperative cancellation of the active imaging worker."""
        if self.active_worker is not None:
            self.cancel_btn.setEnabled(False)
            self.phase_lbl.setText("Cancelling and flushing checkpoint…")
            self.active_worker.cancel()

    def _set_controls_locked(self, running: bool) -> None:
        self.start_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        self.pick_device_btn.setEnabled(not running)
        self.browse_source_btn.setEnabled(not running)
        self.browse_dest_btn.setEnabled(not running)
        self.dest_edit.setEnabled(not running)
        self.block_size_combo.setEnabled(not running)
        self.resume_cb.setEnabled(not running)
        self.skip_trim_cb.setEnabled(not running)
        self.skip_scrape_cb.setEnabled(not running)

    def update_progress(self, progress: ImagingProgress) -> None:
        """Update live telemetry widgets from an ImagingProgress snapshot."""
        label, tone = _PHASE_LABELS.get(
            progress.phase, (f"Pass {progress.pass_number}: {progress.phase}", "primary")
        )
        self.phase_lbl.setText(label)
        self.pass_badge.set_badge(f"Pass {progress.pass_number}", tone)
        pct = progress.progress_percent
        self.progress_bar.setValue(int(pct))
        self.bytes_copied_lbl.setText(
            f"{format_size(progress.bytes_finished)} / {format_size(progress.total_bytes)} "
            f"({pct:.1f}%)"
        )
        sector_size = (
            self.source_device.logical_sector_size if self.source_device is not None else 512
        )
        bad_count = progress.bad_bytes // max(1, sector_size)
        self.bad_sectors_lbl.setText(f"{bad_count:,}")
        self.elapsed_lbl.setText(f"{progress.elapsed_seconds:.1f} s")
        self.sector_lbl.setText(f"Sector {progress.current_sector:,}")

    def _on_completed(self, result: ImagingResult) -> None:
        self.last_result = result
        self.progress_bar.set_active(False)
        sector_size = (
            self.source_device.logical_sector_size if self.source_device is not None else 512
        )
        total_bytes = result.total_sectors * sector_size
        finished_bytes = result.finished_sectors * sector_size
        pct = (
            (result.finished_sectors / result.total_sectors * 100.0)
            if result.total_sectors
            else 0.0
        )
        self.progress_bar.setValue(int(pct))
        self.bytes_copied_lbl.setText(
            f"{format_size(finished_bytes)} / {format_size(total_bytes)} ({pct:.1f}%)"
        )
        self.bad_sectors_lbl.setText(f"{result.bad_sectors:,}")
        self.elapsed_lbl.setText(f"{result.elapsed_seconds:.1f} s")
        dd_map = result.image_path.with_suffix(f"{result.image_path.suffix}.map")
        bad_json = result.image_path.with_suffix(f"{result.image_path.suffix}.badsectors.json")
        self.map_path_lbl.setText(str(dd_map))
        self.badsectors_path_lbl.setText(str(bad_json))

        if result.is_complete and result.bad_sectors == 0:
            self.pass_badge.set_badge("Complete", "ok")
            self.phase_lbl.setText("Image acquisition complete")
            hash_note = f"SHA-256: {result.sha256_hash}" if result.sha256_hash else "SHA-256: —"
            self.result_banner.set_content(
                "Image complete (100% of sectors read)",
                f"Saved to {result.image_path}\n{hash_note}\n"
                f"Map: {dd_map.name}  ·  Metadata: {result.metadata_path.name}",
                "ok",
                "check",
            )
        else:
            self.pass_badge.set_badge("Incomplete", "warn")
            self.phase_lbl.setText("Image acquisition finished with unreadable sectors")
            self.result_banner.set_content(
                f"Image incomplete: {result.bad_sectors:,} unreadable sector(s)",
                f"Recovered {result.finished_sectors:,} of {result.total_sectors:,} sectors "
                f"({pct:.1f}%). Unreadable sectors are zero-filled in {result.image_path.name} "
                f"and logged in {bad_json.name}.",
                "warn",
                "alert",
            )
        self.result_banner.setVisible(True)
        self.scan_result_btn.setVisible(result.image_path.exists())

    def _on_cancelled(self) -> None:
        self.progress_bar.set_active(False)
        self.pass_badge.set_badge("Cancelled", "warn")
        self.phase_lbl.setText("Imaging cancelled — checkpoint saved")
        self.result_banner.set_content(
            "Imaging cancelled",
            "Progress was flushed and saved to the .map.json checkpoint. "
            "Enable 'Resume from existing .map' to continue later.",
            "warn",
            "pause",
        )
        self.result_banner.setVisible(True)

    def _on_failed(self, error_msg: str) -> None:
        self.progress_bar.set_active(False)
        self.pass_badge.set_badge("Failed", "bad")
        self.phase_lbl.setText("Imaging failed")
        self.result_banner.set_content(
            "Imaging failed",
            error_msg,
            "bad",
            "alert",
        )
        self.result_banner.setVisible(True)

    def _on_worker_finished(self) -> None:
        self.active_worker = None
        self._set_controls_locked(False)
        self._validate_inputs()

    def _on_open_acquired_image(self) -> None:
        if self.last_result is not None and self.last_result.image_path.exists():
            self.scan_image_requested.emit(str(self.last_result.image_path))

    def closeEvent(self, event: Any) -> None:  # noqa: N802
        if self._owns_source_device and self.source_device is not None:
            with contextlib.suppress(Exception):
                self.source_device.close()
                self.source_device = None
        super().closeEvent(event)
