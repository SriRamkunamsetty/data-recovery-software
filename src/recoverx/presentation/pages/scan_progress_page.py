"""Live scan progress: ring, phases, metrics, sector map and log. Real data only."""

from __future__ import annotations

import logging
import time
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QPlainTextEdit, QVBoxLayout, QWidget

from recoverx.domain.scan import ScanProgress
from recoverx.presentation.device_view import format_size
from recoverx.presentation.pages.base import Page
from recoverx.presentation.widgets.core import (
    Badge,
    Button,
    Card,
    IconView,
    SmoothProgress,
    StatusDot,
    make_label,
)
from recoverx.presentation.widgets.viz import DiskMap, ProgressRing

logger = logging.getLogger(__name__)

_PHASES: dict[str, tuple[str, str, str]] = {
    "validating_source": (
        "Validating source",
        "Checking source device identity and read-only access.",
        "primary",
    ),
    "triage": (
        "Health check",
        "Inspecting sector 0, partition layout, and encryption signatures.",
        "primary",
    ),
    "analyzing_partitions": (
        "Analyzing partitions",
        "Reading MBR, GPT, and searching for lost volume boot sectors.",
        "primary",
    ),
    "lost_volumes": (
        "Searching for lost volumes",
        "Looking for boot sectors where the partition table is missing.",
        "warn",
    ),
    "metadata": (
        "Reading filesystem metadata",
        "Walking directory tables to find deleted entries with their names.",
        "primary",
    ),
    "metadata_recovery": (
        "Reading filesystem metadata",
        "Walking directory tables to find deleted entries with their names.",
        "primary",
    ),
    "metadata_completed": (
        "Filesystem metadata read",
        "Finished reading directory tables across detected volumes.",
        "ok",
    ),
    "carving": (
        "Signature carving",
        "Reading sectors and matching known file signatures, then validating structure.",
        "accent",
    ),
    "deep_carving": (
        "Signature carving",
        "Reading sectors and matching known file signatures, then validating structure.",
        "accent",
    ),
    "merging": (
        "Merging results",
        "Deduplicating carved and metadata candidates without discarding metadata.",
        "primary",
    ),
    "completed": (
        "Scan complete",
        "All scheduled scan passes have finished.",
        "ok",
    ),
}

_PHASE_STAGE: dict[str, tuple[str, str]] = {
    "validating_source": ("validating_source", "Validate"),
    "triage": ("triage", "Triage"),
    "analyzing_partitions": ("analyzing_partitions", "Partitions"),
    "lost_volumes": ("lost_volumes", "Lost volumes"),
    "metadata": ("metadata", "Metadata"),
    "metadata_recovery": ("metadata", "Metadata"),
    "metadata_completed": ("metadata", "Metadata"),
    "carving": ("carving", "Carving"),
    "deep_carving": ("carving", "Carving"),
    "merging": ("merging", "Merge"),
    "completed": ("completed", "Complete"),
}


def _format_time(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


class ScanProgressPage(Page):
    """Shows live scan progress from the worker's ScanProgress updates."""

    cancel_requested = Signal()

    def __init__(self, parent: Any = None) -> None:
        super().__init__(
            "Scanning",
            "Reading the source read-only. You can leave this page; the scan keeps running.",
            "Scan Progress Page",
            "Page displaying real-time scan progress, read speed, candidates found and "
            "activity log",
            parent,
        )
        self._start_time = time.monotonic()
        self._last_bytes = 0
        self._last_time = time.monotonic()
        self._last_candidates = 0
        self._seen_phases: list[str] = []
        self._phase_badges: dict[str, Badge] = {}
        self._logical_sector_size = 512
        self._finished = False
        self._build()
        self.reset()
        self._apply_running(False)
        self._finished = False

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        self.cancel_btn = Button("Cancel scan", "danger", "x")
        self.cancel_btn.clicked.connect(self.cancel_requested.emit)
        self.header.action_row.addWidget(self.cancel_btn)

        # main card
        main = Card(padding=24)
        row = QHBoxLayout()
        row.setSpacing(28)
        self.radial_ring = ProgressRing(190)
        row.addWidget(self.radial_ring, 0, Qt.AlignmentFlag.AlignVCenter)
        col = QVBoxLayout()
        col.setSpacing(8)
        self.phase_label = make_label("Starting scan", "h2", wrap=True)
        self.phase_desc = make_label("", "body", wrap=True)
        col.addWidget(self.phase_label)
        col.addWidget(self.phase_desc)
        col.addSpacing(6)
        self.progress_bar = SmoothProgress()
        col.addWidget(self.progress_bar)
        meta = QHBoxLayout()
        self.bytes_lbl = make_label("0 B / 0 B (0.0%)", "mono")
        self.eta_lbl = make_label("", "caption")
        meta.addWidget(self.bytes_lbl)
        meta.addStretch(1)
        meta.addWidget(self.eta_lbl)
        col.addLayout(meta)
        self.offset_lbl = make_label("Position: sector 0", "mono")
        col.addWidget(self.offset_lbl)
        self.phase_row = QHBoxLayout()
        self.phase_row.setSpacing(8)
        self.phase_row.addStretch(1)
        col.addSpacing(4)
        col.addLayout(self.phase_row)
        row.addLayout(col, 1)
        main.body.addLayout(row)
        self.content_layout.addWidget(main)

        # metrics
        grid = QGridLayout()
        grid.setSpacing(14)
        self.data_read_metric = self._tile(grid, 0, "Data read", "0 B", "database")
        self.throughput_lbl = self._tile(grid, 1, "Read speed", "0.0 MB/s", "activity")
        self.elapsed_lbl = self._tile(grid, 2, "Elapsed", "00:00", "clock")
        self.candidates_lbl = self._tile(grid, 3, "Candidates found", "0 candidates", "file")
        self.bad_lbl = self._tile(grid, 4, "Unreadable sectors", "0", "alert")
        gw = QWidget()
        gw.setLayout(grid)
        self.content_layout.addWidget(gw)

        # disk map
        mc = Card(padding=20)
        head = QHBoxLayout()
        head.addWidget(make_label("Sector map", "h2"))
        head.addStretch(1)
        head.addWidget(make_label("Progress of the current pass", "caption"))
        mc.body.addLayout(head)
        self.disk_map = DiskMap(rows=6)
        mc.body.addWidget(self.disk_map)
        self.bad_sector_summary_lbl = make_label("", "warn", wrap=True)
        self.bad_sector_summary_lbl.setAccessibleName("Bad sectors summary")
        self.bad_sector_summary_lbl.hide()
        mc.body.addWidget(self.bad_sector_summary_lbl)
        self.content_layout.addWidget(mc)

        # log
        lc = Card(padding=20)
        lh = QHBoxLayout()
        lh.setSpacing(8)
        lh.addWidget(make_label("Activity log", "h2"))
        self.live_dot = StatusDot("ok", pulse=True, size=12)
        lh.addWidget(self.live_dot)
        self.live_lbl = make_label("Live", "caption")
        lh.addWidget(self.live_lbl)
        lh.addStretch(1)
        lc.body.addLayout(lh)
        self.terminal_log = QPlainTextEdit()
        self.terminal_log.setReadOnly(True)
        self.terminal_log.setMinimumHeight(150)
        self.terminal_log.setMaximumBlockCount(1000)
        self.terminal_log.setPlaceholderText("Waiting for scan activity…")
        lc.body.addWidget(self.terminal_log)
        self.content_layout.addWidget(lc)
        self.content_layout.addStretch(1)

    def _tile(self, grid: QGridLayout, col: int, caption: str, value: str, icon: str) -> Any:
        card = Card(padding=16)
        top = QHBoxLayout()
        top.addWidget(make_label(caption, "caption"))
        top.addStretch(1)
        top.addWidget(IconView(icon if icon != "database" else "disk", "text3", 16))
        card.body.addLayout(top)
        val = make_label(value, "metric", wrap=True)
        card.body.addWidget(val)
        grid.addWidget(card, 0, col)
        grid.setColumnStretch(col, 1)
        return val

    # ------------------------------------------------------------------ state
    def set_running(self, running: bool) -> None:
        """Start or stop all live animations (False marks the scan as finished)."""
        self._finished = not running
        self._apply_running(running)

    def _apply_running(self, running: bool) -> None:
        self.radial_ring.set_active(running)
        self.progress_bar.set_active(running)
        self.disk_map.set_active(running)
        self.live_dot.set_tone("ok" if running else "neutral", running)
        self.live_lbl.setText("Live" if running else "Idle")
        self.cancel_btn.setEnabled(running)

    def set_sector_size(self, sector_size: int) -> None:
        """Set the logical sector size (bytes) used to compute byte offsets."""
        if sector_size > 0:
            self._logical_sector_size = int(sector_size)

    def reset(self) -> None:
        """Reset all counters and state before starting a new scan."""
        self._start_time = time.monotonic()
        self._last_bytes = 0
        self._last_time = time.monotonic()
        self._last_candidates = 0
        self._seen_phases = []
        for b in self._phase_badges.values():
            b.hide()
            b.deleteLater()
        self._phase_badges = {}
        self.progress_bar.setValue(0)
        self.radial_ring.set_value(0)
        self.radial_ring.set_status_text("Starting")
        self.phase_label.setText("Starting scan")
        self.phase_desc.setText("Opening the source read-only and preparing the scan.")
        self.bytes_lbl.setText("0 B / 0 B (0.0%)")
        self.eta_lbl.setText("")
        self.data_read_metric.setText("0 B")
        self.candidates_lbl.setText("0 candidates")
        self.bad_lbl.setText("0")
        self.elapsed_lbl.setText("00:00")
        self.throughput_lbl.setText("0.0 MB/s")
        self.offset_lbl.setText("Position: sector 0")
        self.disk_map.reset()
        self.bad_sector_summary_lbl.setText("")
        self.bad_sector_summary_lbl.hide()
        self.terminal_log.clear()
        self.append_log("INFO", "Source opened read-only.")
        self.append_log("INFO", "Scan started.")
        self._finished = False
        self._apply_running(True)

    def append_log(self, level: str, msg: str) -> None:
        """Append a timestamped entry to the activity log."""
        self.terminal_log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {level:<5} {msg}")

    def _note_phase(self, phase: str) -> None:
        stage_key, badge_label = _PHASE_STAGE.get(
            phase, (phase, phase.replace("_", " ").capitalize())
        )
        tone = _PHASES.get(phase, ("", "", "primary"))[2]
        if stage_key in self._phase_badges:
            existing = self._phase_badges[stage_key]
            existing.set_badge(badge_label, tone)
            return
        if self._seen_phases:
            prev = self._phase_badges.get(self._seen_phases[-1])
            if prev is not None:
                prev.set_badge(prev.text(), "ok")
        self._seen_phases.append(stage_key)
        badge = Badge(badge_label, tone, dot=True)
        self._phase_badges[stage_key] = badge
        self.phase_row.insertWidget(self.phase_row.count() - 1, badge)
        title = _PHASES.get(phase, (badge_label, "", tone))[0]
        self.append_log("INFO", f"Phase started: {title}")

    def update_progress(
        self,
        progress: ScanProgress,
        logical_sector_size: int | None = None,
    ) -> None:
        """Update metrics from a real ScanProgress."""
        if logical_sector_size is not None and logical_sector_size > 0:
            self._logical_sector_size = int(logical_sector_size)
        if not self._finished and not self.cancel_btn.isEnabled():
            self._apply_running(True)
        pct = 0.0
        if progress.total_bytes > 0:
            pct = min(100.0, progress.bytes_scanned / progress.total_bytes * 100.0)
        title, desc, tone = _PHASES.get(
            progress.phase,
            (
                progress.phase.replace("_", " ").capitalize(),
                "Processing storage blocks.",
                "primary",
            ),
        )
        self._note_phase(progress.phase)
        self.phase_label.setText(title)
        self.phase_desc.setText(desc)
        self.progress_bar.setValue(int(pct))
        self.radial_ring.set_value(pct)
        self.radial_ring.set_status_text(
            "Complete" if progress.phase == "completed" else title.split()[0]
        )
        scanned, total = format_size(progress.bytes_scanned), format_size(progress.total_bytes)
        self.bytes_lbl.setText(f"{scanned} / {total} ({pct:.1f}%)")
        self.data_read_metric.setText(scanned)
        n = progress.candidates_found
        self.candidates_lbl.setText(f"{n:,} candidate{'s' if n != 1 else ''}")
        self.bad_lbl.setText(f"{progress.bad_sectors_found:,}")
        self.disk_map.set_progress(
            pct / 100.0,
            tone,
            bad_sectors=progress.bad_sectors_found,
        )
        if progress.bad_sectors_found > 0:
            self.bad_sector_summary_lbl.setText(
                f"{progress.bad_sectors_found:,} unreadable sector(s) encountered — "
                "marked in red on the sector map."
            )
            self.bad_sector_summary_lbl.show()
        else:
            self.bad_sector_summary_lbl.hide()
        if n > self._last_candidates:
            self.disk_map.ping()
            self.append_log("FOUND", f"{n - self._last_candidates} new candidate(s), {n:,} total")
        self._last_candidates = n
        now = time.monotonic()
        elapsed = now - self._start_time
        self.elapsed_lbl.setText(_format_time(elapsed))
        dt = now - self._last_time
        if dt >= 0.5:
            mb_s = (progress.bytes_scanned - self._last_bytes) / (1024 * 1024) / dt
            self.throughput_lbl.setText(f"{max(mb_s, 0.0):.1f} MB/s")
            self._last_bytes, self._last_time = progress.bytes_scanned, now
        if elapsed > 3 and 0.5 < pct < 99.5:
            remaining = elapsed * (100.0 - pct) / pct
            self.eta_lbl.setText(f"About {_format_time(remaining)} left (estimate)")
        else:
            self.eta_lbl.setText("")
        byte_offset = progress.current_sector * self._logical_sector_size
        self.offset_lbl.setText(
            f"Position: sector {progress.current_sector:,} (offset 0x{byte_offset:X})"
        )
