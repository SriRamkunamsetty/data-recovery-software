"""Core UI components. All of them paint from the live palette, so theme switches are instant."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPointF,
    QPropertyAnimation,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from recoverx.presentation.design import icons, motion, tokens
from recoverx.presentation.design.tokens import R_LG, R_MD


def pal() -> tokens.Palette:
    """Return the active palette."""
    return tokens.palette()


def tone_color(tone: str) -> str:
    """Resolve a tone or palette attribute name to a hex colour."""
    p = pal()
    if hasattr(p, tone) and isinstance(getattr(p, tone), str):
        return str(getattr(p, tone))
    return p.tone(tone)


def qcolor(hex_color: str, alpha: float = 1.0) -> QColor:
    """Build a QColor with the given alpha."""
    c = QColor(hex_color)
    c.setAlphaF(alpha)
    return c


class WrapLabel(QLabel):
    """Word-wrapped label that always reserves the height its text needs at the current width.

    Qt does not reliably propagate height-for-width through nested layouts, which clips wrapped
    text inside cards. Setting the minimum height from ``heightForWidth`` fixes that at the source.
    """

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.setMinimumWidth(40)

    def _fit(self) -> None:
        w = self.width()
        if w <= 0:
            return
        h = self.heightForWidth(w)
        if h > 0 and h != self.minimumHeight():
            self.setMinimumHeight(h)

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit()

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self._fit()
        self.updateGeometry()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        self._fit()


def make_label(
    text: str = "", role: str = "body", wrap: bool = False, selectable: bool = False
) -> QLabel:
    """Create a QLabel styled through the ``role`` property."""
    lbl: QLabel = WrapLabel(text) if wrap else QLabel(text)
    lbl.setProperty("role", role)
    if selectable:
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return lbl


class ElidedLabel(QLabel):
    """Single-line label that elides with an ellipsis (and a tooltip) instead of clipping."""

    def __init__(self, text: str = "", role: str = "h3", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setProperty("role", role)
        self._full = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(24)
        self.set_full_text(text)

    def set_full_text(self, text: str) -> None:
        """Set the label text."""
        self._full = text
        self._refresh()

    def setText(self, text: str) -> None:  # noqa: N802
        self.set_full_text(text)

    def text(self) -> str:
        """Return the full (un-elided) text."""
        return self._full

    def _refresh(self) -> None:
        w = max(self.width(), 24)
        shown = self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, w)
        QLabel.setText(self, shown)
        self.setToolTip(self._full if shown != self._full else "")

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._refresh()

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(
            self.fontMetrics().horizontalAdvance(self._full) + 2, super().sizeHint().height()
        )


class IconView(QWidget):
    """A vector icon drawn in a palette colour at paint time (theme aware)."""

    def __init__(
        self, name: str, tone: str = "text2", size: int = 20, parent: QWidget | None = None
    ):
        super().__init__(parent)
        self._name, self._tone, self._size = name, tone, size
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_icon(self, name: str, tone: str | None = None) -> None:
        """Change the icon (and optionally its tone)."""
        self._name = name
        if tone:
            self._tone = tone
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.drawPixmap(0, 0, icons.pixmap(self._name, tone_color(self._tone), self._size))


class IconBadge(QWidget):
    """A tinted rounded square with a centred icon."""

    def __init__(
        self, name: str, tone: str = "primary", size: int = 40, parent: QWidget | None = None
    ):
        super().__init__(parent)
        self._name, self._tone, self._size = name, tone, size
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_icon(self, name: str, tone: str | None = None) -> None:
        """Change the icon (and optionally its tone)."""
        self._name = name
        if tone:
            self._tone = tone
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = tone_color(self._tone)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), self._size * 0.28, self._size * 0.28)
        painter.fillPath(path, qcolor(color, 0.14))
        inner = int(self._size * 0.5)
        painter.drawPixmap(
            (self._size - inner) // 2,
            (self._size - inner) // 2,
            icons.pixmap(self._name, color, inner),
        )


class Badge(QWidget):
    """A compact status pill. Sized from its text so it never clips."""

    def __init__(
        self, text: str = "", tone: str = "neutral", dot: bool = False, parent: Any = None
    ):
        super().__init__(parent)
        self._text, self._tone, self._dot = text, tone, dot
        f = QFont(self.font())
        f.setPixelSize(11)
        f.setWeight(QFont.Weight.DemiBold)
        self.setFont(f)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(text)

    def text(self) -> str:
        """Return the badge text."""
        return self._text

    def set_badge(self, text: str, tone: str | None = None) -> None:
        """Update text and tone."""
        self._text = text
        if tone:
            self._tone = tone
        self.setAccessibleName(text)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = QFontMetrics(self.font())
        return QSize(
            fm.horizontalAdvance(self._text) + 22 + (12 if self._dot else 0), fm.height() + 10
        )

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = tone_color(self._tone)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, r.height() / 2, r.height() / 2)
        painter.fillPath(path, qcolor(color, 0.14))
        painter.setPen(QPen(qcolor(color, 0.30), 1))
        painter.drawPath(path)
        x = 11.0
        if self._dot:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(color))
            painter.drawEllipse(QPointF(x, r.center().y()), 3, 3)
            x += 9
        painter.setPen(qcolor(color))
        painter.setFont(self.font())
        painter.drawText(
            QRectF(x, 0, self.width() - x - 10, self.height()),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            self._text,
        )


class Button(QPushButton):
    """Custom-painted button with hover/press easing (primary, secondary, ghost, danger)."""

    def __init__(
        self,
        text: str = "",
        variant: str = "secondary",
        icon_name: str | None = None,
        parent: QWidget | None = None,
        compact: bool = False,
    ) -> None:
        super().__init__(text, parent)
        self._variant, self._icon_name, self._compact = variant, icon_name, compact
        self._kb = False
        self._hover = motion.HoverState(self)
        self._press = motion.HoverState(self, 90)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)

    def set_icon_name(self, name: str | None) -> None:
        """Change the leading icon."""
        self._icon_name = name
        self.updateGeometry()
        self.update()

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        self.updateGeometry()

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = QFontMetrics(self.font())
        w = fm.horizontalAdvance(self.text()) + (40 if not self._compact else 28)
        if self._icon_name:
            w += 24 if self.text() else 4
        return QSize(max(w, 40), 32 if self._compact else 40)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return self.sizeHint()

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover.to(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        self._hover.to(0.0)
        self._press.to(0.0)
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._press.to(1.0)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._press.to(0.0)
        super().mouseReleaseEvent(event)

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

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            self.setCursor(
                Qt.CursorShape.PointingHandCursor
                if self.isEnabled()
                else Qt.CursorShape.ArrowCursor
            )

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        h, pr = self._hover.value, self._press.value
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        if pr:
            rect = rect.adjusted(0, 0.8 * pr, 0, 0.8 * pr)
        v = self._variant
        if v == "primary":
            fill = tokens.mix(p.primary, p.primary_hover, h)
            border, fg = fill, QColor(p.on_primary)
        elif v == "danger":
            fill = qcolor(p.bad, 0.12 + 0.10 * h)
            border, fg = qcolor(p.bad, 0.40 + 0.2 * h), QColor(p.bad)
        elif v == "ghost":
            fill = qcolor(p.text, 0.0 + 0.07 * h)
            border, fg = QColor(Qt.GlobalColor.transparent), tokens.mix(p.text2, p.text, h)
        else:
            fill = tokens.mix(p.surface2, p.surface3, h)
            border, fg = tokens.mix(p.border, p.border_strong, h), QColor(p.text)
        if not self.isEnabled():
            fill.setAlphaF(fill.alphaF() * 0.5)
            border.setAlphaF(border.alphaF() * 0.5)
            fg = qcolor(p.text3, 0.7 if v != "primary" else 0.85)
            if v == "primary":
                fill = qcolor(p.primary, 0.30)
                border = qcolor(p.primary, 0.30)
                fg = qcolor(p.on_primary, 0.6)
        path = QPainterPath()
        path.addRoundedRect(rect, 10, 10)
        painter.fillPath(path, fill)
        painter.setPen(QPen(border, 1))
        painter.drawPath(path)
        if self._kb and self.isEnabled():
            ring = QPainterPath()
            ring.addRoundedRect(rect.adjusted(-2, -2, 2, 2), 12, 12)
            painter.setPen(QPen(qcolor(p.primary, 0.75), 1.6))
            painter.drawPath(ring)
        fm = QFontMetrics(self.font())
        tw = fm.horizontalAdvance(self.text())
        iw = 18 if self._icon_name else 0
        gap = 8 if (iw and tw) else 0
        x = rect.center().x() - (tw + iw + gap) / 2
        if self._icon_name:
            painter.drawPixmap(
                int(x),
                int(rect.center().y() - iw / 2),
                icons.pixmap(self._icon_name, fg.name(), iw, stroke=2.0),
            )
            x += iw + gap
        painter.setPen(fg)
        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f)
        painter.drawText(
            QRectF(x, rect.top(), tw + 4, rect.height()),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            self.text(),
        )


class Card(QFrame):
    """Rounded surface with smooth hover, optional tint, selection and click support."""

    clicked = Signal()

    def __init__(
        self,
        tone: str = "neutral",
        interactive: bool = False,
        padding: int = 20,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._tone, self._interactive, self._selected = tone, interactive, False
        self._kb = False
        self._hover = motion.HoverState(self, 180)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(padding, padding, padding, padding)
        self.body.setSpacing(10)
        if interactive:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def set_selected(self, selected: bool) -> None:
        """Mark the card as the current selection."""
        self._selected = selected
        self.update()

    def is_selected(self) -> bool:
        """Return True when selected."""
        return self._selected

    def set_tone(self, tone: str) -> None:
        """Change the accent tone."""
        self._tone = tone
        self.update()

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        if self._interactive:
            self._hover.to(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        self._hover.to(0.0)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if (
            self._interactive
            and event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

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

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if self._interactive and event.key() in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Space,
        ):
            self.clicked.emit()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        h = self._hover.value
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        path = QPainterPath()
        path.addRoundedRect(rect, R_LG, R_LG)
        painter.fillPath(path, QColor(p.surface))
        accent = tone_color(self._tone) if self._tone != "neutral" else None
        if self._selected:
            accent = p.primary
        if accent:
            g = QLinearGradient(rect.topLeft(), rect.bottomRight())
            g.setColorAt(0.0, qcolor(accent, 0.15 if not self._selected else 0.12))
            g.setColorAt(1.0, qcolor(accent, 0.02))
            painter.fillPath(path, g)
        if h:
            painter.fillPath(path, qcolor(p.text, 0.035 * h))
        if self._selected:
            border = QColor(p.primary)
            width = 1.6
        elif accent:
            border = tokens.mix(p.border, accent, 0.35 + 0.3 * h)
            width = 1.0
        else:
            border = tokens.mix(
                p.border, p.border_strong if not self._interactive else p.primary, h * 0.7
            )
            width = 1.0
        painter.setPen(QPen(border, width))
        painter.drawPath(path)
        if self._kb and self._interactive:
            ring = QPainterPath()
            ring.addRoundedRect(rect.adjusted(-2, -2, 2, 2), R_LG + 2, R_LG + 2)
            painter.setPen(QPen(qcolor(p.primary, 0.7), 1.6))
            painter.drawPath(ring)


class StatusDot(QWidget):
    """A small dot with an optional pulsing halo ("live" indicator)."""

    def __init__(self, tone: str = "ok", pulse: bool = True, size: int = 14, parent: Any = None):
        super().__init__(parent)
        self._tone, self._pulse, self._size = tone, pulse, size
        self.setFixedSize(size, size)
        self._loop = motion.Loop(self, 1900)

    def set_tone(self, tone: str, pulse: bool | None = None) -> None:
        """Change colour and pulse state."""
        self._tone = tone
        if pulse is not None:
            self._pulse = pulse
        self._sync()
        self.update()

    def _sync(self) -> None:
        if self._pulse and self.isVisible():
            self._loop.start()
        else:
            self._loop.stop()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        self._sync()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        super().hideEvent(event)
        self._loop.stop()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = tone_color(self._tone)
        c = QPointF(self.width() / 2, self.height() / 2)
        core = self._size * 0.2
        if self._pulse and self._loop.running():
            t = self._loop.value
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(qcolor(color, 0.35 * (1 - t)))
            painter.drawEllipse(
                c, core + (self._size / 2 - core) * t, core + (self._size / 2 - core) * t
            )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(color))
        painter.drawEllipse(c, core, core)


class Banner(QFrame):
    """Inline message with an icon, title and wrapped body text."""

    def __init__(
        self, tone: str = "primary", icon_name: str = "info", parent: QWidget | None = None
    ):
        super().__init__(parent)
        self._tone = tone
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 14, 16, 14)
        row.setSpacing(14)
        self.icon = IconBadge(icon_name, tone, 36)
        row.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(3)
        self.title_lbl = make_label("", "h3", wrap=True)
        self.message_lbl = make_label("", "body", wrap=True, selectable=True)
        col.addWidget(self.title_lbl)
        col.addWidget(self.message_lbl)
        row.addLayout(col, 1)
        self.action_row = QHBoxLayout()
        row.addLayout(self.action_row)

    def set_content(
        self, title: str, message: str = "", tone: str | None = None, icon_name: str | None = None
    ) -> None:
        """Update the banner text, tone and icon."""
        self.title_lbl.setText(title)
        self.message_lbl.setText(message)
        self.message_lbl.setVisible(bool(message))
        if tone:
            self._tone = tone
        self.icon.set_icon(icon_name or "info", self._tone)
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        color = tone_color(self._tone)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        path = QPainterPath()
        path.addRoundedRect(rect, R_MD, R_MD)
        painter.fillPath(path, qcolor(color, 0.09))
        painter.setPen(QPen(qcolor(color, 0.32), 1))
        painter.drawPath(path)


class EmptyState(QWidget):
    """Centred placeholder with icon, title, message and optional actions."""

    def __init__(
        self, icon_name: str, title: str, message: str = "", parent: QWidget | None = None
    ):
        super().__init__(parent)
        col = QVBoxLayout(self)
        col.setContentsMargins(24, 32, 24, 32)
        col.setSpacing(10)
        col.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon = IconBadge(icon_name, "primary", 56)
        col.addWidget(self.icon, 0, Qt.AlignmentFlag.AlignHCenter)
        self.title_lbl = make_label(title, "h2", wrap=True)
        self.title_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.message_lbl = make_label(message, "body", wrap=True)
        self.message_lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.message_lbl.setMaximumWidth(460)
        col.addWidget(self.title_lbl)
        msg_row = QHBoxLayout()
        msg_row.addStretch(1)
        msg_row.addWidget(self.message_lbl, 100)
        msg_row.addStretch(1)
        col.addLayout(msg_row)
        self.action_row = QHBoxLayout()
        self.action_row.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        col.addLayout(self.action_row)

    def set_content(self, title: str, message: str, icon_name: str | None = None) -> None:
        """Update the placeholder text/icon."""
        self.title_lbl.setText(title)
        self.message_lbl.setText(message)
        if icon_name:
            self.icon.set_icon(icon_name)


class KeyValueGrid(QWidget):
    """Definition list whose values wrap instead of being cut off."""

    def __init__(self, columns: int = 2, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(14)
        self._grid.setVerticalSpacing(14)
        self._cols, self._n = columns, 0
        for c in range(columns):
            self._grid.setColumnStretch(c, 1)

    def add(self, key: str, value: str = "—", mono: bool = False) -> QLabel:
        """Add a key/value cell and return the value label."""
        cell = QWidget()
        col = QVBoxLayout(cell)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)
        col.addWidget(make_label(key, "caption"))
        val = make_label(value, "mono" if mono else "value", wrap=True, selectable=True)
        col.addWidget(val)
        self._grid.addWidget(cell, self._n // self._cols, self._n % self._cols)
        self._n += 1
        return val


class PageHeader(QWidget):
    """Page title, subtitle and a right-aligned action area."""

    def __init__(self, title: str, subtitle: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        col = QVBoxLayout()
        col.setSpacing(4)
        self.title_lbl = make_label(title, "title", wrap=True)
        self.subtitle_lbl = make_label(subtitle, "subtitle", wrap=True)
        col.addWidget(self.title_lbl)
        col.addWidget(self.subtitle_lbl)
        row.addLayout(col, 1)
        self.action_row = QHBoxLayout()
        self.action_row.setSpacing(10)
        row.addLayout(self.action_row)


class Segmented(QWidget):
    """Pill-shaped tab switcher with a sliding thumb."""

    current_changed = Signal(int)

    def __init__(self, items: list[str], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items, self._index = items, 0
        self._kb = False
        self._thumb = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(240)
        self._anim.setEasingCurve(motion.EASE_OUT)
        self._anim.valueChanged.connect(self._on_anim)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def _widths(self) -> list[int]:
        fm = QFontMetrics(self.font())
        return [fm.horizontalAdvance(t) + 36 for t in self._items]

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(sum(self._widths()) + 8, 42)

    def current_index(self) -> int:
        """Return the active segment."""
        return self._index

    def set_current(self, index: int, emit: bool = True) -> None:
        """Activate a segment."""
        if not 0 <= index < len(self._items) or index == self._index:
            return
        self._anim.stop()
        self._anim.setStartValue(self._thumb)
        self._anim.setEndValue(float(index))
        self._index = index
        if motion.reduced_motion():
            self._thumb = float(index)
            self.update()
        else:
            self._anim.start()
        if emit:
            self.current_changed.emit(index)

    def _on_anim(self, v: float) -> None:
        self._thumb = float(v)
        self.update()

    def _segment_at(self, x: float) -> int:
        acc = 4.0
        for i, w in enumerate(self._widths()):
            if x < acc + w:
                return i
            acc += w
        return len(self._items) - 1

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self.set_current(self._segment_at(event.position().x()))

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

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Left:
            self.set_current(self._index - 1)
        elif event.key() == Qt.Key.Key_Right:
            self.set_current(self._index + 1)
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        outer = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(outer, 12, 12)
        painter.fillPath(path, QColor(p.surface))
        painter.setPen(QPen(QColor(p.border), 1))
        painter.drawPath(path)
        widths = self._widths()
        lo = int(self._thumb)
        hi = min(lo + 1, len(widths) - 1)
        frac = self._thumb - lo
        x_lo = 4.0 + sum(widths[:lo])
        x_hi = 4.0 + sum(widths[:hi])
        x = x_lo + (x_hi - x_lo) * frac
        w = widths[lo] + (widths[hi] - widths[lo]) * frac
        thumb = QRectF(x, 4, w, self.height() - 8)
        tp = QPainterPath()
        tp.addRoundedRect(thumb, 9, 9)
        painter.fillPath(tp, qcolor(p.primary, 0.20))
        painter.setPen(QPen(qcolor(p.primary, 0.45), 1))
        painter.drawPath(tp)
        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f)
        acc = 4.0
        for i, label in enumerate(self._items):
            active = i == self._index
            painter.setPen(QColor(p.text if active else p.text2))
            painter.drawText(
                QRectF(acc, 0, widths[i], self.height()), int(Qt.AlignmentFlag.AlignCenter), label
            )
            acc += widths[i]
        if self._kb:
            ring = QPainterPath()
            ring.addRoundedRect(outer.adjusted(-2, -2, 2, 2), 14, 14)
            painter.setPen(QPen(qcolor(p.primary, 0.7), 1.6))
            painter.drawPath(ring)


class SmoothProgress(QProgressBar):
    """Progress bar whose fill eases to new values and shows a moving sheen while active."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setTextVisible(False)
        self.setFixedHeight(10)
        self._shown = 0.0
        self._active = False
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(420)
        self._anim.setEasingCurve(motion.EASE_OUT)
        self._anim.valueChanged.connect(self._on_anim)
        self._sheen = motion.Loop(self, 1500)
        self.valueChanged.connect(self._retarget)

    def set_active(self, active: bool) -> None:
        """Toggle the sheen animation."""
        self._active = active
        if active and self.isVisible():
            self._sheen.start()
        else:
            self._sheen.stop()
        self.update()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        if self._active:
            self._sheen.start()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        super().hideEvent(event)
        self._sheen.stop()

    def _fraction(self, value: float) -> float:
        span = max(1, self.maximum() - self.minimum())
        return max(0.0, min(1.0, (value - self.minimum()) / span))

    def _retarget(self, value: int) -> None:
        self._anim.stop()
        if motion.reduced_motion():
            self._shown = self._fraction(value)
            self.update()
            return
        self._anim.setStartValue(self._shown)
        self._anim.setEndValue(self._fraction(value))
        self._anim.start()

    def _on_anim(self, v: float) -> None:
        self._shown = float(v)
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect())
        radius = r.height() / 2
        track = QPainterPath()
        track.addRoundedRect(r, radius, radius)
        painter.fillPath(track, QColor(p.surface3))
        if self._shown <= 0:
            return
        fill = QRectF(r.left(), r.top(), max(r.height(), r.width() * self._shown), r.height())
        fp = QPainterPath()
        fp.addRoundedRect(fill, radius, radius)
        g = QLinearGradient(fill.topLeft(), fill.topRight())
        g.setColorAt(0.0, QColor(p.primary))
        g.setColorAt(1.0, QColor(p.accent))
        painter.fillPath(fp, g)
        if self._active and self._sheen.running():
            painter.save()
            painter.setClipPath(fp)
            cx = fill.left() + (fill.width() + 80) * self._sheen.value - 40
            sg = QLinearGradient(cx - 40, 0, cx + 40, 0)
            sg.setColorAt(0.0, qcolor("#FFFFFF", 0.0))
            sg.setColorAt(0.5, qcolor("#FFFFFF", 0.35))
            sg.setColorAt(1.0, qcolor("#FFFFFF", 0.0))
            painter.fillRect(fill, sg)
            painter.restore()


class _Toast(QFrame):
    def __init__(self, text: str, tone: str, icon_name: str) -> None:
        super().__init__()
        self._tone = tone
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 12, 18, 12)
        row.setSpacing(12)
        row.addWidget(IconBadge(icon_name, tone, 32))
        lbl = make_label(text, "value", wrap=True)
        row.addWidget(lbl, 1)
        self.setFixedWidth(360)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        path = QPainterPath()
        path.addRoundedRect(rect, R_MD, R_MD)
        painter.fillPath(path, QColor(p.surface3 if p.is_dark else p.surface))
        painter.setPen(QPen(tokens.mix(p.border_strong, tone_color(self._tone), 0.4), 1))
        painter.drawPath(path)


class ToastHost(QWidget):
    """Overlay that stacks transient notifications in the bottom-right corner."""

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        self._window = window
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._col = QVBoxLayout(self)
        self._col.setContentsMargins(24, 24, 24, 40)
        self._col.setSpacing(10)
        self._col.addStretch(1)
        window.installEventFilter(self)
        self._fit()

    def _fit(self) -> None:
        self.setGeometry(self._window.rect())
        self.raise_()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if obj is self._window and event.type() == QEvent.Type.Resize:
            self._fit()
        return False

    def notify(self, text: str, tone: str = "ok", icon_name: str = "check", ms: int = 4200) -> None:
        """Show a transient message."""
        toast = _Toast(text, tone, icon_name)
        self._col.addWidget(toast, 0, Qt.AlignmentFlag.AlignRight)
        toast.show()
        motion.enter(toast, duration=360, rise=16)
        QTimer.singleShot(ms, lambda: self._dismiss(toast))
        self.raise_()

    def _dismiss(self, toast: _Toast) -> None:
        try:
            effect = QGraphicsOpacityEffect(toast)
            toast.setGraphicsEffect(effect)
            anim = QPropertyAnimation(effect, b"opacity", toast)
            anim.setDuration(260)
            anim.setStartValue(1.0)
            anim.setEndValue(0.0)
            anim.finished.connect(toast.deleteLater)
            anim.start()
        except RuntimeError:
            pass


def on_click(widget: QPushButton, fn: Callable[[], Any]) -> None:
    """Connect a button click to a zero-argument callable."""
    widget.clicked.connect(lambda _checked=False: fn())


class Skeleton(QWidget):
    """Shimmering placeholder block shown while data loads."""

    def __init__(self, height: int = 120, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(height)
        self._loop = motion.Loop(self, 1400)

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        self._loop.start()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        super().hideEvent(event)
        self._loop.stop()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, R_LG, R_LG)
        painter.fillPath(path, QColor(p.surface))
        painter.setPen(QPen(QColor(p.border), 1))
        painter.drawPath(path)
        painter.setClipPath(path)
        x = rect.left() - rect.width() * 0.4 + rect.width() * 1.8 * self._loop.value
        g = QLinearGradient(x, 0, x + rect.width() * 0.4, 0)
        g.setColorAt(0.0, qcolor(p.text, 0.0))
        g.setColorAt(0.5, qcolor(p.text, 0.05))
        g.setColorAt(1.0, qcolor(p.text, 0.0))
        painter.fillRect(rect, g)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(qcolor(p.text, 0.07))
        painter.drawRoundedRect(QRectF(20, 22, 38, 38), 10, 10)
        painter.drawRoundedRect(QRectF(72, 26, rect.width() * 0.4, 12), 6, 6)
        painter.drawRoundedRect(QRectF(72, 48, rect.width() * 0.25, 10), 5, 5)
        painter.drawRoundedRect(QRectF(20, rect.height() - 34, rect.width() - 40, 10), 5, 5)


class Chip(QPushButton):
    """Checkable filter pill with an optional count."""

    def __init__(self, text: str, count: int | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._label, self._count = text, count
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._hover = motion.HoverState(self, 140)
        self.setAccessibleName(text)

    def _text(self) -> str:
        return self._label if self._count is None else f"{self._label}  {self._count:,}"

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(QFontMetrics(self.font()).horizontalAdvance(self._text()) + 30, 32)

    def enterEvent(self, event: Any) -> None:  # noqa: N802
        self._hover.to(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        self._hover.to(0.0)
        super().leaveEvent(event)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        h = self._hover.value
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(r, r.height() / 2, r.height() / 2)
        on = self.isChecked()
        painter.fillPath(path, qcolor(p.primary, 0.20) if on else qcolor(p.text, 0.04 * h))
        painter.setPen(
            QPen(qcolor(p.primary, 0.55) if on else tokens.mix(p.border, p.border_strong, h), 1)
        )
        painter.drawPath(path)
        f = QFont(self.font())
        f.setWeight(QFont.Weight.DemiBold if on else QFont.Weight.Medium)
        painter.setFont(f)
        painter.setPen(QColor(p.text if on else p.text2))
        painter.drawText(r, int(Qt.AlignmentFlag.AlignCenter), self._text())
