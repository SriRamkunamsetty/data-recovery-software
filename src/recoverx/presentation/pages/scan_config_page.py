"""Scan configuration: choose how deeply to search. Only options the engine really has."""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QHBoxLayout, QVBoxLayout, QWidget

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


class ScanConfigurationPage(Page):
    """Pick a scan mode and review advanced options."""

    scan_requested = Signal(bool, bool)  # enable_carving, scan_lost_volumes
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
            "If this drive is failing or making noise, create an image first (recoverx "
            "image) and scan the "
            "image instead. Repeated full reads can make a degrading drive worse.",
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

    def _on_start_scan_clicked(self) -> None:
        self.scan_requested.emit(self.carving_cb.isChecked(), self.lost_vol_cb.isChecked())
