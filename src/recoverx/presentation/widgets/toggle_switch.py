"""Animated on/off switch."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Property, QPropertyAnimation, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QAbstractButton, QWidget

from recoverx.presentation.design import motion
from recoverx.presentation.widgets.core import pal, qcolor


class ToggleSwitch(QAbstractButton):
    """Checkable switch with a sliding knob."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setFixedSize(46, 26)
        self._pos = 0.0
        self._kb = False
        self._anim = QPropertyAnimation(self, b"position", self)
        self._anim.setDuration(200)
        self._anim.setEasingCurve(motion.EASE_OUT)
        self.toggled.connect(self._on_toggled)

    def focusInEvent(self, event: Any) -> None:  # noqa: N802
        super().focusInEvent(event)
        self._kb = event.reason() in (
            Qt.FocusReason.TabFocusReason,
            Qt.FocusReason.BacktabFocusReason,
            Qt.FocusReason.ShortcutFocusReason,
        )
        self.update()

    def focusOutEvent(self, event: Any) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self._kb = False
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(46, 26)

    def get_position(self) -> float:
        """Return the knob position (0..1)."""
        return self._pos

    def set_position(self, pos: float) -> None:
        """Set the knob position (0..1)."""
        self._pos = pos
        self.update()

    position = Property(float, get_position, set_position)

    def _on_toggled(self, checked: bool) -> None:
        target = 1.0 if checked else 0.0
        if motion.reduced_motion() or not self.isVisible():
            self.set_position(target)
            return
        self._anim.stop()
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(target)
        self._anim.start()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        track = QPainterPath()
        track.addRoundedRect(r, r.height() / 2, r.height() / 2)
        off, on = QColor(p.surface3), QColor(p.primary)
        t = self._pos
        col = QColor(
            round(off.red() + (on.red() - off.red()) * t),
            round(off.green() + (on.green() - off.green()) * t),
            round(off.blue() + (on.blue() - off.blue()) * t),
        )
        painter.fillPath(track, col)
        painter.setPen(QPen(QColor(p.border_strong) if t < 0.5 else QColor(p.primary), 1))
        painter.drawPath(track)
        d = r.height() - 6
        x = r.left() + 3 + (r.width() - d - 6) * t
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#FFFFFF") if t > 0.5 else qcolor(p.text2, 1.0))
        painter.drawEllipse(QRectF(x, r.top() + 3, d, d))
        if self._kb:
            ring = QPainterPath()
            ring.addRoundedRect(r.adjusted(-2, -2, 2, 2), r.height() / 2 + 2, r.height() / 2 + 2)
            painter.setPen(QPen(qcolor(p.primary, 0.7), 1.6))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(ring)
