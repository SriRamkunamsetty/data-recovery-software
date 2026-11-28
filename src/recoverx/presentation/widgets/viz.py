"""Live visualisations: progress ring, disk map and donut chart."""

from __future__ import annotations

import math
import time
from typing import Any

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QConicalGradient, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from recoverx.presentation.design import fonts, motion
from recoverx.presentation.widgets.core import pal, qcolor, tone_color


class ProgressRing(QWidget):
    """Circular progress with gradient arc, eased value and a rotating scanner while active."""

    def __init__(self, size: int = 190, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._target = 0.0
        self._shown = 0.0
        self._status = ""
        self._active = False
        self._side = size
        self.setMinimumSize(size, size)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(500)
        self._anim.setEasingCurve(motion.EASE_OUT)
        self._anim.valueChanged.connect(self._on_anim)
        self._spin = motion.Loop(self, 2600)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._side, self._side)

    def heightForWidth(self, w: int) -> int:  # noqa: N802
        return w

    def set_value(self, value: float) -> None:
        """Set progress in percent (0-100)."""
        self._target = max(0.0, min(100.0, float(value)))
        self._anim.stop()
        if motion.reduced_motion():
            self._shown = self._target
            self.update()
            return
        self._anim.setStartValue(self._shown)
        self._anim.setEndValue(self._target)
        self._anim.start()

    def value(self) -> float:
        """Return the target progress in percent."""
        return self._target

    def set_status_text(self, text: str) -> None:
        """Set the caption shown under the percentage."""
        self._status = text
        self.update()

    def status_text(self) -> str:
        """Return the caption text."""
        return self._status

    def set_active(self, active: bool) -> None:
        """Toggle the rotating scanner arc."""
        self._active = active
        if active and self.isVisible():
            self._spin.start()
        else:
            self._spin.stop()
        self.update()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        if self._active:
            self._spin.start()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        super().hideEvent(event)
        self._spin.stop()

    def _on_anim(self, v: float) -> None:
        self._shown = float(v)
        self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(self.width(), self.height())
        thick = max(10.0, side * 0.075)
        rect = QRectF(
            (self.width() - side) / 2 + thick,
            (self.height() - side) / 2 + thick,
            side - 2 * thick,
            side - 2 * thick,
        )
        painter.setPen(
            QPen(QColor(p.surface3), thick, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        )
        painter.drawArc(rect, 0, 360 * 16)
        span = -int(360 * 16 * self._shown / 100.0)
        if self._shown > 0.05:
            grad = QConicalGradient(rect.center(), 90)
            grad.setColorAt(0.0, QColor(p.primary))
            grad.setColorAt(max(0.01, self._shown / 100.0), QColor(p.accent))
            grad.setColorAt(1.0, QColor(p.primary))
            glow = QPen(
                qcolor(p.primary, 0.16), thick * 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap
            )
            painter.setPen(glow)
            painter.drawArc(rect, 90 * 16, span)
            painter.setPen(QPen(grad, thick, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawArc(rect, 90 * 16, span)
        if self._active and self._spin.running() and self._shown < 100:
            angle = int(-self._spin.value * 360 * 16) + 90 * 16
            painter.setPen(
                QPen(
                    qcolor(p.accent, 0.85),
                    thick * 0.45,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                )
            )
            painter.drawArc(
                rect.adjusted(-thick * 0.9, -thick * 0.9, thick * 0.9, thick * 0.9), angle, -26 * 16
            )
        big = QFont(fonts.display_family())
        big.setPixelSize(int(side * 0.2))
        big.setWeight(QFont.Weight.Bold)
        painter.setFont(big)
        painter.setPen(QColor(p.text))
        pct = f"{self._shown:.0f}%"
        fm = QFontMetrics(big)
        painter.drawText(
            QRectF(0, self.height() / 2 - fm.height() * 0.78, self.width(), fm.height()),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            pct,
        )
        small = QFont(self.font())
        small.setPixelSize(max(11, int(side * 0.07)))
        painter.setFont(small)
        painter.setPen(QColor(p.text3))
        sfm = QFontMetrics(small)
        text = sfm.elidedText(self._status, Qt.TextElideMode.ElideRight, int(side * 0.62))
        painter.drawText(
            QRectF(0, self.height() / 2 + fm.height() * 0.28, self.width(), sfm.height() + 4),
            int(Qt.AlignmentFlag.AlignHCenter),
            text,
        )


class DiskMap(QWidget):
    """Sector map: scanned cells fill in as the scan advances; bad sectors show in red."""

    def __init__(self, rows: int = 7, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows = rows
        self._fraction = 0.0
        self._tone = "primary"
        self._active = False
        self._bad_sectors = 0
        self._bad_fractions: list[float] = []
        self._pings: list[float] = []
        self._clock = motion.Loop(self, 1600)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(rows * 15 + 4)

    @property
    def bad_sectors(self) -> int:
        """Return the latest recorded bad-sector count."""
        return self._bad_sectors

    def set_progress(
        self,
        fraction: float,
        tone: str | None = None,
        bad_sectors: int | None = None,
    ) -> None:
        """Set the scanned fraction (0..1), optional phase tone, and bad-sector count."""
        self._fraction = max(0.0, min(1.0, fraction))
        if tone:
            self._tone = tone
        if bad_sectors is not None:
            clean_bad = max(0, int(bad_sectors))
            if clean_bad > self._bad_sectors:
                self._bad_fractions.append(min(0.9999, self._fraction))
            elif clean_bad == 0:
                self._bad_fractions.clear()
            self._bad_sectors = clean_bad
        self.update()

    def reset(self) -> None:
        """Clear progress, bad-sector markers, and ripples."""
        self._fraction = 0.0
        self._bad_sectors = 0
        self._bad_fractions.clear()
        self._pings.clear()
        self.update()

    def set_active(self, active: bool) -> None:
        """Run the head animation while a scan is active."""
        self._active = active
        if active and self.isVisible():
            self._clock.start()
        else:
            self._clock.stop()
        self.update()

    def ping(self) -> None:
        """Emit a ripple at the current head (called when a real candidate is found)."""
        self._pings.append(time.monotonic())
        self._pings = self._pings[-4:]
        self.update()

    def showEvent(self, event: Any) -> None:  # noqa: N802
        super().showEvent(event)
        if self._active:
            self._clock.start()

    def hideEvent(self, event: Any) -> None:  # noqa: N802
        super().hideEvent(event)
        self._clock.stop()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cell, gap = 11, 4
        cols = max(8, (self.width() + gap) // (cell + gap))
        total = cols * self._rows
        head = int(self._fraction * total)
        base = tone_color(self._tone)
        x0 = (self.width() - (cols * (cell + gap) - gap)) / 2
        pulse = 0.5 + 0.5 * math.sin(self._clock.value * 2 * math.pi) if self._active else 0.6
        bad_indices = (
            {min(total - 1, int(f * total)) for f in self._bad_fractions} if total else set()
        )
        if self._bad_sectors > 0 and not bad_indices and total > 0:
            bad_indices.add(min(total - 1, head))
        painter.setPen(Qt.PenStyle.NoPen)
        for i in range(total):
            x = x0 + (i % cols) * (cell + gap)
            y = 2 + (i // cols) * (cell + gap)
            if i in bad_indices and (i <= head or self._fraction >= 1.0):
                painter.setBrush(qcolor(p.bad, 0.90))
            elif i < head:
                dist = head - i
                alpha = 0.52 + 0.36 * max(0.0, 1.0 - dist / 14.0)
                painter.setBrush(qcolor(base, min(0.92, alpha)))
            elif i == head and self._active:
                painter.setBrush(qcolor(p.accent, 0.6 + 0.4 * pulse))
            elif i == head and self._fraction >= 1.0:
                painter.setBrush(qcolor(base, 0.52))
            else:
                painter.setBrush(qcolor(p.surface3, 0.75))
            painter.drawRoundedRect(QRectF(x, y, cell, cell), 3, 3)
        if self._pings:
            hx = x0 + (head % cols) * (cell + gap) + cell / 2
            hy = 2 + (head // cols) * (cell + gap) + cell / 2
            now = time.monotonic()
            keep = []
            for t0 in self._pings:
                age = (now - t0) / 1.2
                if age < 1:
                    keep.append(t0)
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.setPen(QPen(qcolor(p.ok, 0.8 * (1 - age)), 1.6))
                    painter.drawEllipse(QPointF(hx, hy), 6 + 26 * age, 6 + 26 * age)
            self._pings = keep


class Donut(QWidget):
    """Donut chart with an animated sweep-in. Colours follow the active palette."""

    ORDER = ("primary", "accent", "ok", "warn", "text3")

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._data: dict[str, int] = {}
        self._grow = 1.0
        self.setMinimumSize(180, 180)
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(900)
        self._anim.setEasingCurve(motion.EASE_OUT)
        self._anim.valueChanged.connect(self._on)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(200, 200)

    def _on(self, v: float) -> None:
        self._grow = float(v)
        self.update()

    def set_data(self, data: dict[str, int]) -> None:
        """Set category counts and replay the sweep-in animation."""
        self._data = {k: int(v) for k, v in data.items()}
        self._anim.stop()
        if motion.reduced_motion():
            self._grow = 1.0
            self.update()
            return
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.start()

    def total_count(self) -> int:
        """Return the sum of all category counts."""
        return sum(self._data.values())

    @classmethod
    def color_for(cls, index: int) -> str:
        """Return the hex colour used for the n-th category."""
        return tone_color(cls.ORDER[index % len(cls.ORDER)])

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        side = min(self.width(), self.height())
        thick = side * 0.14
        rect = QRectF(
            (self.width() - side) / 2 + thick / 2,
            (self.height() - side) / 2 + thick / 2,
            side - thick,
            side - thick,
        )
        painter.setPen(
            QPen(QColor(p.surface3), thick, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap)
        )
        painter.drawArc(rect, 0, 360 * 16)
        total = self.total_count()
        if total > 0:
            start = 90.0
            for i, (_name, count) in enumerate(self._data.items()):
                if count <= 0:
                    continue
                sweep = 360.0 * count / total * self._grow
                gap = 2.5 if len([c for c in self._data.values() if c > 0]) > 1 else 0
                painter.setPen(
                    QPen(
                        QColor(self.color_for(i)),
                        thick,
                        Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.FlatCap,
                    )
                )
                painter.drawArc(rect, int(start * 16), int(-(max(0.0, sweep - gap)) * 16))
                start -= sweep
        big = QFont(fonts.display_family())
        big.setPixelSize(int(side * 0.19))
        big.setWeight(QFont.Weight.Bold)
        painter.setFont(big)
        painter.setPen(QColor(p.text))
        fm = QFontMetrics(big)
        painter.drawText(
            QRectF(0, self.height() / 2 - fm.height() * 0.78, self.width(), fm.height()),
            int(Qt.AlignmentFlag.AlignHCenter),
            f"{total:,}" if total else "0",
        )
        small = QFont(self.font())
        small.setPixelSize(12)
        painter.setFont(small)
        painter.setPen(QColor(p.text3))
        painter.drawText(
            QRectF(0, self.height() / 2 + fm.height() * 0.25, self.width(), 20),
            int(Qt.AlignmentFlag.AlignHCenter),
            "files" if total else "no data yet",
        )
