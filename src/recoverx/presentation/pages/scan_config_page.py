"""Scan configuration: choose how deeply to search. Only options the engine really has."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QHBoxLayout, QVBoxLayout, QWidget

from recoverx.carving.registry import SignatureRegistry
from recoverx.presentation.pages.base import Page
from recoverx.presentation.widgets.core import (
    Badge,
    Banner,
    Button,
    Card,
    ElidedLabel,
    IconBadge,
    IconView,
    make_label,
)
from recoverx.presentation.widgets.toggle_switch import ToggleSwitch

logger = logging.getLogger(__name__)

_WORKER_CHOICES: tuple[tuple[str, int], ...] = (
    ("1 worker (sequential)", 1),
    ("2 workers", 2),
    ("4 workers", 4),
    ("8 workers", 8),
)


@dataclass(frozen=True)
class ScanConfiguration:
    """User-selected scan parameters from ScanConfigurationPage."""

    enable_carving: bool = False
    scan_lost_volumes: bool = True
    workers: int = 1
    enable_fragment_reassembly: bool = False


class ScanConfigurationPage(Page):
    """Pick a scan mode and review advanced options."""

    scan_requested = Signal(bool, bool)  # enable_carving, scan_lost_volumes
    scan_configured = Signal(object)  # ScanConfiguration
    back_requested = Signal()

    def __init__(self, parent: Any = None) -> None:
        super().__init__(
            "Configure scan",
            "Choose how deeply RecoverX should look. You can run a deeper scan later.",
            "Scan Configuration Page",
            "Page for selecting scan depth, filesystem analysis and file signature carving options",
            parent,
        )
        self.device_summary_text = ""
        self._selected_mode = 0
        self._build()
        self._select_mode(0)

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        change = Button("Change source", "ghost", "arrow-left", compact=True)
        change.clicked.connect(self.back_requested.emit)
        self.header.action_row.addWidget(change)
        self.subtitle = self.header.subtitle_lbl

        # target
        self.target_card = Card(padding=16)
        row = QHBoxLayout()
        row.setSpacing(14)
        row.addWidget(IconBadge("drive", "primary", 40))
        col = QVBoxLayout()
        col.setSpacing(0)
        col.addWidget(make_label("SOURCE", "eyebrow"))
        self.media_info_lbl = ElidedLabel(
            "No source selected. Go back and choose a device or image.", "h3"
        )
        col.addWidget(self.media_info_lbl)
        row.addLayout(col, 1)
        self.target_card.body.addLayout(row)
        self.content_layout.addWidget(self.target_card)

        # modes
        self.content_layout.addWidget(make_label("Scan mode", "h2"))
        modes = QHBoxLayout()
        modes.setSpacing(16)
        self.card_quick = self._mode_card(
            0,
            "bolt",
            "accent",
            "Quick scan",
            "Recommended",
            "Reads the filesystem to find deleted files that still have their names and folders.",
            [
                "Reads FAT, exFAT and NTFS structures for deleted entries",
                "Keeps original names, folders and timestamps where they survive",
                "Also searches for lost partitions and boot sectors",
            ],
            "Fastest. A good first step for most drives.",
        )
        self.card_deep = self._mode_card(
            1,
            "scan",
            "primary",
            "Deep scan",
            "Thorough",
            "Adds signature carving: reads every sector looking for known file formats.",
            [
                "Everything in Quick scan",
                "Finds files even when the filesystem is damaged or gone",
                "Carved files have no original names or folders",
            ],
            "Slower. Reads the whole device, so image failing drives first.",
        )
        modes.addWidget(self.card_quick, 1)
        modes.addWidget(self.card_deep, 1)
        mw = QWidget()
        mw.setLayout(modes)
        self.content_layout.addWidget(mw)

        self.carving_warning = Banner("warn", "alert")
        self.carving_warning.set_content(
            "Deep scan reads the whole device",
            "If this drive is failing or making noise, create an image first using Disk imaging "
            "and scan the image instead. Repeated full reads can make a degrading drive worse.",
            "warn",
            "alert",
        )
        self.carving_warning.setVisible(False)
        self.content_layout.addWidget(self.carving_warning)

        # formats
        formats = sorted({s.format_name for s in SignatureRegistry.default_registry().signatures})
        fcard = Card(padding=20)
        fcard.body.addWidget(make_label(f"Formats recognised by deep scan ({len(formats)})", "h2"))
        fcard.body.addWidget(
            make_label(
                "Deep scan matches these file signatures and checks each file's structure. "
                "Other formats are not searched.",
                "caption",
                wrap=True,
            )
        )
        chips = QHBoxLayout()
        chips.setSpacing(8)
        for name in formats:
            chips.addWidget(Badge(name, "primary"))
        chips.addStretch(1)
        cw = QWidget()
        cw.setLayout(chips)
        fcard.body.addWidget(cw)
        self.content_layout.addWidget(fcard)

        # advanced
        acard = Card(padding=20)
        acard.body.setSpacing(16)
        acard.body.addWidget(make_label("Advanced options", "h2"))
        self.lost_vol_cb = ToggleSwitch()
        self.lost_vol_cb.setChecked(True)
        acard.body.addLayout(
            self._option_row(
                self.lost_vol_cb,
                "Search for lost partitions",
                "Scans for boot sectors when the partition table is missing or damaged.",
            )
        )
        self.carving_cb = ToggleSwitch()
        self.carving_cb.setChecked(False)
        self.carving_cb.toggled.connect(self._on_carving_toggled)
        acard.body.addLayout(
            self._option_row(
                self.carving_cb,
                "Enable deep signature carving",
                "Turned on automatically by Deep scan. Needs a full pass over the device.",
            )
        )

        workers_row = QHBoxLayout()
        workers_row.setSpacing(16)
        wcol = QVBoxLayout()
        wcol.setSpacing(2)
        wcol.addWidget(make_label("Parallel carving workers", "h3"))
        wcol.addWidget(
            make_label(
                "Worker threads for signature validation during Deep scan (default 1 sequential; "
                "increase to 2, 4, or 8 for fast SSDs or disk images).",
                "caption",
                wrap=True,
            )
        )
        workers_row.addLayout(wcol, 1)
        self.workers_combo = QComboBox()
        self.workers_combo.setAccessibleName("Parallel carving workers selector")
        for label, count in _WORKER_CHOICES:
            self.workers_combo.addItem(label, count)
        self.workers_combo.setCurrentIndex(0)
        workers_row.addWidget(self.workers_combo, 0, Qt.AlignmentFlag.AlignVCenter)
        acard.body.addLayout(workers_row)

        self.fragment_reassembly_cb = QCheckBox("Experimental bi-fragment gap carving (JPEG & MP4)")
        self.fragment_reassembly_cb.setAccessibleName(
            "Experimental bi-fragment gap carving checkbox"
        )
        self.fragment_reassembly_cb.setChecked(False)
        acard.body.addWidget(self.fragment_reassembly_cb)
        acard.body.addWidget(
            make_label(
                "Attempts two-fragment reassembly across small unallocated gaps for JPEG and MP4 "
                "files during Deep scan. Results are marked Reassembled and must still pass "
                "structural validation.",
                "caption",
                wrap=True,
            )
        )
        self.content_layout.addWidget(acard)
        self.content_layout.addStretch(1)

        foot = self.add_footer()
        foot.row.addWidget(IconView("lock", "ok", 18))
        foot.row.addWidget(
            make_label("Scanning only reads. Nothing is written to the source.", "body"), 1
        )
        back = Button("Back", "secondary", "arrow-left")
        back.clicked.connect(self.back_requested.emit)
        self.start_scan_btn = Button("Start scan", "primary", "play")
        self.start_scan_btn.setEnabled(False)
        self.start_scan_btn.clicked.connect(self._on_start_scan_clicked)
        foot.row.addWidget(back)
        foot.row.addWidget(self.start_scan_btn)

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

    def _mode_card(
        self,
        index: int,
        icon: str,
        tone: str,
        title: str,
        badge: str,
        text: str,
        points: list[str],
        foot: str,
    ) -> Card:
        card = Card(interactive=True, padding=22)
        card.setAccessibleName(f"{title} option")
        top = QHBoxLayout()
        top.addWidget(IconBadge(icon, tone, 44))
        top.addStretch(1)
        top.addWidget(Badge(badge, tone if tone != "primary" else "primary"))
        card.body.addLayout(top)
        card.body.addWidget(make_label(title, "h2"))
        card.body.addWidget(make_label(text, "body", wrap=True))
        for p in points:
            r = QHBoxLayout()
            r.setSpacing(10)
            tick = QWidget()
            tl = QVBoxLayout(tick)
            tl.setContentsMargins(0, 3, 0, 0)
            tl.addWidget(IconView("check", "ok", 16))
            r.addWidget(tick, 0, Qt.AlignmentFlag.AlignTop)
            r.addWidget(make_label(p, "value", wrap=True), 1)
            card.body.addLayout(r)
        card.body.addStretch(1)
        card.body.addWidget(make_label(foot, "caption", wrap=True))
        card.clicked.connect(lambda i=index: self._select_mode(i))
        return card

    # ------------------------------------------------------------------ logic
    def _select_mode(self, index: int) -> None:
        self._selected_mode = index
        self.card_quick.set_selected(index == 0)
        self.card_deep.set_selected(index == 1)
        self.carving_cb.setChecked(index == 1)
        self.lost_vol_cb.setChecked(True)

    def _on_carving_toggled(self, checked: bool) -> None:
        self.carving_warning.setVisible(checked)
        self.card_quick.set_selected(not checked)
        self.card_deep.set_selected(checked)

    def set_target_info(self, summary_text: str) -> None:
        """Set summary information about the target storage device."""
        self.device_summary_text = summary_text
        self.media_info_lbl.setText(summary_text)
        self.subtitle.setText(f"Choose how deeply RecoverX should look at {summary_text}.")
        self.start_scan_btn.setEnabled(True)

    def current_configuration(self) -> ScanConfiguration:
        """Return the current ScanConfiguration from UI controls."""
        workers = int(self.workers_combo.currentData() or 1)
        return ScanConfiguration(
            enable_carving=self.carving_cb.isChecked(),
            scan_lost_volumes=self.lost_vol_cb.isChecked(),
            workers=workers,
            enable_fragment_reassembly=self.fragment_reassembly_cb.isChecked(),
        )

    def _on_start_scan_clicked(self) -> None:
        cfg = self.current_configuration()
        self.scan_requested.emit(cfg.enable_carving, cfg.scan_lost_volumes)
        self.scan_configured.emit(cfg)
