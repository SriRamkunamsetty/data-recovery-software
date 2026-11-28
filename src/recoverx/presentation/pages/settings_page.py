"""Settings: appearance, demo mode and an honest capability table."""

from __future__ import annotations

import logging
import os
from typing import Any

from PySide6.QtCore import QRectF, QSettings, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeyEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from recoverx._version import __version__
from recoverx.presentation.capabilities import capability_rows
from recoverx.presentation.design import motion, tokens
from recoverx.presentation.pages.base import Page
from recoverx.presentation.theme import apply_theme
from recoverx.presentation.widgets.core import Badge, Card, IconView, make_label, pal, qcolor
from recoverx.presentation.widgets.toggle_switch import ToggleSwitch

logger = logging.getLogger(__name__)

_MODES = {
    "light": ("#F3F5FA", "#FFFFFF", "#E1E6F0", "#4560E8", "#C9D1E1"),
    "dark": ("#0A0D14", "#111723", "#222C40", "#6C8CFF", "#2F3C58"),
}


def load_saved_theme() -> str | None:
    """Return the saved theme name, if any (skipped under pytest)."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    value = QSettings("RecoverX", "RecoverX").value("theme", None)
    return value if value in ("light", "dark") else None


class ThemeCard(QAbstractButton):
    """Clickable preview tile for a theme."""

    def __init__(self, mode: str, label: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mode, self._label, self._selected = mode, label, False
        self._hover = motion.HoverState(self, 160)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(f"{label} theme")
        self._kb = False

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(200, 150)

    def set_selected(self, selected: bool) -> None:
        """Mark this tile as the active theme."""
        self._selected = selected
        self.update()

    def is_selected(self) -> bool:
        """Return True when this theme is active."""
        return self._selected

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover.to(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self._hover.to(0.0)
        super().leaveEvent(event)

    def focusInEvent(self, event: Any) -> None:  # noqa: N802
        super().focusInEvent(event)
        self._kb = event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
        )
        self.update()

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self._kb = False
        self.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        bg, surf, line, prim, edge = (QColor(c) for c in _MODES[self._mode])
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        outer = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(outer, 14, 14)
        painter.fillPath(path, QColor(p.surface))
        border = (
            QColor(p.primary)
            if self._selected
            else tokens.mix(p.border, p.border_strong, self._hover.value)
        )
        painter.setPen(QPen(border, 1.8 if self._selected else 1))
        painter.drawPath(path)
        # mini window preview
        prev = QRectF(outer.left() + 14, outer.top() + 14, outer.width() - 28, outer.height() - 58)
        pp = QPainterPath()
        pp.addRoundedRect(prev, 8, 8)
        painter.fillPath(pp, bg)
        painter.setPen(QPen(edge, 1))
        painter.drawPath(pp)
        side = QRectF(prev.left(), prev.top(), prev.width() * 0.26, prev.height())
        painter.save()
        painter.setClipPath(pp)
        painter.fillRect(side, surf)
        painter.restore()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(prim)
        painter.drawRoundedRect(
            QRectF(side.left() + 8, side.top() + 12, side.width() - 16, 7), 3.5, 3.5
        )
        painter.setBrush(line)
        painter.drawRoundedRect(
            QRectF(side.left() + 8, side.top() + 26, side.width() - 22, 6), 3, 3
        )
        painter.drawRoundedRect(
            QRectF(side.left() + 8, side.top() + 38, side.width() - 16, 6), 3, 3
        )
        card = QRectF(
            side.right() + 10, prev.top() + 12, prev.width() - side.width() - 20, prev.height() - 24
        )
        painter.setBrush(surf)
        painter.setPen(QPen(line, 1))
        painter.drawRoundedRect(card, 5, 5)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(prim)
        painter.drawRoundedRect(
            QRectF(card.left() + 8, card.top() + 8, card.width() * 0.4, 6), 3, 3
        )
        painter.setBrush(line)
        painter.drawRoundedRect(
            QRectF(card.left() + 8, card.top() + 22, card.width() - 16, 5), 2.5, 2.5
        )
        painter.setPen(QColor(p.text))
        f = painter.font()
        f.setWeight(f.Weight.DemiBold)
        painter.setFont(f)
        painter.drawText(
            QRectF(outer.left(), outer.bottom() - 40, outer.width(), 32),
            int(Qt.AlignmentFlag.AlignCenter),
            self._label,
        )
        if self._selected:
            painter.drawPixmap(
                int(outer.right() - 30), int(outer.top() + 10), _check_pixmap(p.primary)
            )
        if self._kb:
            ring = QPainterPath()
            ring.addRoundedRect(outer.adjusted(-2, -2, 2, 2), 16, 16)
            painter.setPen(QPen(qcolor(p.primary, 0.7), 1.6))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(ring)


def _check_pixmap(color: str):  # type: ignore[no-untyped-def]
    from recoverx.presentation.design import icons

    return icons.pixmap("check", color, 20, stroke=2.4)


class SettingsPage(Page):
    """Application settings."""

    theme_changed = Signal(str)  # theme name
    demo_mode_toggled = Signal(bool)

    def __init__(self, parent: Any = None) -> None:
        super().__init__(
            "Settings",
            "Appearance, demo mode and what this build can do.",
            "Settings Page",
            "Application settings for appearance, demo mode and engine capabilities",
            parent,
        )
        self.is_demo_mode = False
        self._build()
        self._sync_theme(tokens.palette().name)

    def _build(self) -> None:
        ap = Card(padding=22)
        ap.body.setSpacing(16)
        ap.body.addWidget(make_label("Appearance", "h2"))
        row = QHBoxLayout()
        row.setSpacing(16)
        self.light_rb = ThemeCard("light", "Light")
        self.dark_rb = ThemeCard("dark", "Dark")
        self.light_card, self.dark_card = self.light_rb, self.dark_rb
        self.light_rb.clicked.connect(lambda _c=False: self._select_theme_mode(0))
        self.dark_rb.clicked.connect(lambda _c=False: self._select_theme_mode(1))
        row.addWidget(self.light_rb)
        row.addWidget(self.dark_rb)
        row.addStretch(1)
        ap.body.addLayout(row)
        self.content_layout.addWidget(ap)

        dm = Card(padding=22)
        r = QHBoxLayout()
        r.setSpacing(16)
        col = QVBoxLayout()
        col.setSpacing(3)
        col.addWidget(make_label("Demo mode", "h2"))
        col.addWidget(
            make_label(
                "Loads a synthetic in-memory FAT test image with known deleted files, "
                "for trying the app "
                "without a real disk. A banner is shown while it is on.",
                "body",
                wrap=True,
            )
        )
        r.addLayout(col, 1)
        self.demo_cb = ToggleSwitch()
        self.demo_cb.setAccessibleName("Enable demo mode")
        self.demo_cb.toggled.connect(self._on_demo_toggled)
        r.addWidget(self.demo_cb, 0, Qt.AlignmentFlag.AlignVCenter)
        dm.body.addLayout(r)
        self.content_layout.addWidget(dm)

        cap = Card(padding=22)
        cap.body.setSpacing(14)
        cap.body.addWidget(make_label("What this build can do", "h2"))
        cap.body.addWidget(
            make_label(
                "Beta means implemented and tested on generated images, but not yet "
                "validated against "
                "independent tools and real devices.",
                "caption",
                wrap=True,
            )
        )
        for name, detail, label, tone in capability_rows():
            line = QHBoxLayout()
            line.setSpacing(16)
            c = QVBoxLayout()
            c.setSpacing(1)
            c.addWidget(make_label(name, "h3"))
            c.addWidget(make_label(detail, "caption", wrap=True))
            line.addLayout(c, 1)
            line.addWidget(Badge(label, tone, dot=True), 0, Qt.AlignmentFlag.AlignVCenter)
            holder = QWidget()
            holder.setLayout(line)
            cap.body.addWidget(holder)
        self.content_layout.addWidget(cap)

        ab = Card(padding=22)
        ab.body.setSpacing(10)
        ab.body.addWidget(make_label("About RecoverX", "h2"))
        for icon, text in (
            (
                "lock",
                "Source devices are opened read-only. RecoverX never formats, repairs or "
                "writes to them.",
            ),
            ("shield", "No network access in core recovery. Nothing is uploaded."),
            ("info", f"Version {__version__}"),
        ):
            rr = QHBoxLayout()
            rr.setSpacing(12)
            rr.addWidget(IconView(icon, "text2", 18), 0, Qt.AlignmentFlag.AlignTop)
            rr.addWidget(make_label(text, "body", wrap=True), 1)
            ab.body.addLayout(rr)
        self.content_layout.addWidget(ab)
        self.content_layout.addStretch(1)

    def _sync_theme(self, name: str) -> None:
        self.dark_rb.set_selected(name == "dark")
        self.light_rb.set_selected(name == "light")

    def _select_theme_mode(self, mode_idx: int) -> None:
        name = "dark" if mode_idx == 1 else "light"
        self._sync_theme(name)
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, name)
        if "PYTEST_CURRENT_TEST" not in os.environ:
            QSettings("RecoverX", "RecoverX").setValue("theme", name)
        self.theme_changed.emit(name)

    def _on_demo_toggled(self, checked: bool) -> None:
        self.is_demo_mode = checked
        self.demo_mode_toggled.emit(checked)
