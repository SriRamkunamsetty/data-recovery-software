"""Navigation rail with a sliding selection highlight, plus the brand mark."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QAbstractButton, QSizePolicy, QVBoxLayout, QWidget

from recoverx.presentation.design import icons, motion
from recoverx.presentation.widgets.core import pal, qcolor, tone_color

_BRAND_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<defs><linearGradient id="g" x1="4" y1="2" x2="28" y2="30" gradientUnits="userSpaceOnUse">'
    '<stop offset="0" stop-color="{c1}"/><stop offset="1" stop-color="{c2}"/>'
    "</linearGradient></defs>"
    '<path d="M7 2h13l7 7v18a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3V5a3 3 0 0 1 3-3z" fill="url(#g)"/>'
    '<path d="M20 2v5a2 2 0 0 0 2 2h5z" fill="#fff" fill-opacity=".28"/>'
    '<path d="M12 23V10h5a3.5 3.5 0 0 1 0 7h-5M17 17l4 6" stroke="#fff" stroke-width="2.6" '
    'fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


def brand_svg(c1: str, c2: str) -> bytes:
    """Return the RecoverX logo SVG with the given gradient colours."""
    return _BRAND_SVG.format(c1=c1, c2=c2).encode()


class BrandMark(QWidget):
    """The RecoverX logo, tinted from the active palette."""

    def __init__(self, size: int = 36, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        renderer = QSvgRenderer(QByteArray(brand_svg(p.primary, p.accent)))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        renderer.render(painter, QRectF(self.rect()))


class NavItem(QAbstractButton):
    """A single navigation row (icon, label and optional completion marker)."""

    def __init__(self, icon_name: str, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self.setText(text)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(text)
        self._hover = motion.HoverState(self, 140)
        self._marker: str | None = None
        self._kb = False

    def set_marker(self, marker: str | None) -> None:
        """Show a state marker at the right ('done' draws a check)."""
        self._marker = marker
        self.update()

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
        return QSize(200, 42)

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover.to(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        self._hover.to(0.0)
        super().leaveEvent(event)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        h = self._hover.value
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0, 1, 0, -1)
        if h and not self.isChecked():
            path = QPainterPath()
            path.addRoundedRect(r, 10, 10)
            painter.fillPath(path, qcolor(p.text, 0.05 * h))
        active = self.isChecked()
        color = p.text if active else str(tone_color("text2") if h < 0.5 else p.text)
        icon_color = p.primary if active else (p.text2 if h < 0.5 else p.text)
        painter.drawPixmap(
            16, int(r.center().y() - 10), icons.pixmap(self._icon_name, icon_color, 20)
        )
        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold if active else QFont.Weight.Medium)
        painter.setFont(f)
        painter.setPen(QColor(color))
        fm = QFontMetrics(f)
        text = fm.elidedText(self.text(), Qt.TextElideMode.ElideRight, self.width() - 100)
        painter.drawText(
            QRectF(48, r.top(), self.width() - 80, r.height()),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            text,
        )
        if self._marker == "done":
            painter.drawPixmap(
                self.width() - 32,
                int(r.center().y() - 8),
                icons.pixmap("check", p.ok, 16, stroke=2.2),
            )
        if self._kb:
            ring = QPainterPath()
            ring.addRoundedRect(r.adjusted(1, 1, -1, -1), 10, 10)
            painter.setPen(QPen(qcolor(p.primary, 0.7), 1.5))
            painter.drawPath(ring)


class _SectionLabel(QWidget):
    def __init__(self, text: str) -> None:
        super().__init__()
        self._text = text.upper()
        self.setFixedHeight(34)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        f = QFont(self.font())
        f.setPixelSize(10)
        f.setWeight(QFont.Weight.DemiBold)
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.2)
        painter.setFont(f)
        painter.setPen(QColor(pal().text3))
        painter.drawText(
            QRectF(16, 8, self.width() - 16, 24),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            self._text,
        )


class NavRail(QWidget):
    """Vertical navigation list with an animated highlight that glides between items."""

    currentRowChanged = Signal(int)  # noqa: N815

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[NavItem] = []
        self._current = -1
        self._hl_y = 0.0
        self._hl_h = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(300)
        self._anim.setEasingCurve(motion.EASE_OUT)
        self._anim.valueChanged.connect(self._on_anim)
        self._col = QVBoxLayout(self)
        self._col.setContentsMargins(12, 6, 12, 6)
        self._col.setSpacing(2)
        self._col.addStretch(1)
        self.setAccessibleName("Sidebar Navigation List")

    def add_section(self, title: str) -> None:
        """Insert a small section heading."""
        self._col.insertWidget(self._col.count() - 1, _SectionLabel(title))

    def add_item(self, icon_name: str, text: str) -> int:
        """Append a navigation item and return its row index."""
        item = NavItem(icon_name, text)
        idx = len(self._items)
        item.clicked.connect(lambda _c=False, i=idx: self.setCurrentRow(i))
        self._items.append(item)
        self._col.insertWidget(self._col.count() - 1, item)
        return idx

    def item(self, row: int) -> NavItem:
        """Return the navigation item at a row."""
        return self._items[row]

    def count(self) -> int:
        """Return the total number of navigation items."""
        return len(self._items)

    def find_row(self, text: str) -> int | None:
        """Return the row index matching ``text``, or None when absent."""
        for idx, it in enumerate(self._items):
            if it.text() == text:
                return idx
        return None

    def currentRow(self) -> int:  # noqa: N802
        """Return the selected row."""
        return self._current

    def setCurrentRow(self, row: int) -> None:  # noqa: N802
        """Select a row and glide the highlight to it."""
        if not 0 <= row < len(self._items) or row == self._current:
            return
        self._current = row
        for i, it in enumerate(self._items):
            it.setChecked(i == row)
        self._glide()
        self.currentRowChanged.emit(row)

    def _target(self) -> tuple[float, float]:
        g = self._items[self._current].geometry()
        return float(g.y()), float(g.height())

    def _glide(self) -> None:
        y, h = self._target()
        if self._hl_h == 0 or motion.reduced_motion() or not self.isVisible():
            self._hl_y, self._hl_h = y, h
            self.update()
            return
        self._anim.stop()
        self._anim.setStartValue(self._hl_y)
        self._anim.setEndValue(y)
        self._hl_h = h
        self._anim.start()

    def _on_anim(self, v: float) -> None:
        self._hl_y = float(v)
        self.update()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._current >= 0:
            self._hl_y, self._hl_h = self._target()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        if self._current >= 0:
            self._hl_y, self._hl_h = self._target()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        if self._current < 0 or self._hl_h <= 0:
            return
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(12, self._hl_y + 1, self.width() - 24, self._hl_h - 2)
        path = QPainterPath()
        path.addRoundedRect(r, 10, 10)
        painter.fillPath(path, qcolor(p.primary, 0.14))
        painter.setPen(QPen(qcolor(p.primary, 0.30), 1))
        painter.drawPath(path)
        bar = QPainterPath()
        bar.addRoundedRect(QRectF(r.left(), r.top() + 9, 3, r.height() - 18), 1.5, 1.5)
        painter.fillPath(bar, QColor(p.primary))


def brand_icon(size: int = 256):  # type: ignore[no-untyped-def]
    """Render the brand mark to a QIcon (used as the window icon)."""
    from PySide6.QtGui import QIcon, QPixmap

    px = QPixmap(size, size)
    px.fill(Qt.GlobalColor.transparent)
    painter = QPainter(px)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(brand_svg("#6C8CFF", "#3FD8FF"))).render(
        painter, QRectF(0, 0, size, size)
    )
    painter.end()
    return QIcon(px)
