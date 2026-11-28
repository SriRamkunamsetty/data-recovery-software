"""Motion helpers: entrance animations, hover easing and pulses.

Everything here avoids touching layout geometry (no ``pos`` animation on laid-out widgets), so
animations never fight the layout engine and never clip text.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from PySide6.QtCore import (
    Property,
    QAbstractAnimation,
    QEasingCurve,
    QObject,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QSequentialAnimationGroup,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QGraphicsEffect, QWidget

EASE_OUT = QEasingCurve.Type.OutCubic
EASE_IN_OUT = QEasingCurve.Type.InOutCubic


def reduced_motion() -> bool:
    """Return True when animations should be minimised (env override for tests/accessibility)."""
    import os

    return os.environ.get("RECOVERX_REDUCE_MOTION", "") == "1"


class RiseEffect(QGraphicsEffect):
    """Fade-and-rise entrance effect that does not alter layout geometry."""

    def __init__(self, parent: QObject | None = None, rise: int = 14) -> None:
        super().__init__(parent)
        self._t = 0.0
        self._rise = rise

    def _get_t(self) -> float:
        return self._t

    def _set_t(self, value: float) -> None:
        self._t = value
        self.updateBoundingRect()
        self.update()

    progress = Property(float, _get_t, _set_t)

    def set_progress(self, value: float) -> None:
        """Set the entrance progress (0..1)."""
        self._set_t(value)

    def boundingRectFor(self, rect):  # type: ignore[no-untyped-def]  # noqa: N802
        return rect.adjusted(0, 0, 0, self._rise)

    def draw(self, painter: QPainter) -> None:
        # Newer PySide6 fills the QPoint out-arg and returns QPixmap; older PySide returned a tuple.
        offset = QPoint()
        result: Any = self.sourcePixmap(Qt.CoordinateSystem.LogicalCoordinates, offset)
        if isinstance(result, tuple):
            pix, offset = result[0], result[1]
        else:
            pix = result
        if pix.isNull():
            return
        eased = QEasingCurve(EASE_OUT).valueForProgress(self._t)
        painter.setOpacity(max(0.0, min(1.0, self._t)))
        painter.drawPixmap(QPointF(offset) + QPointF(0, (1.0 - eased) * self._rise), pix)


def enter(widget: QWidget, delay: int = 0, duration: int = 420, rise: int = 14) -> None:
    """Play a fade-and-rise entrance on a widget, then remove the effect."""
    if reduced_motion():
        return
    effect = RiseEffect(widget, rise)
    effect.set_progress(0.0)
    widget.setGraphicsEffect(effect)
    anim = QPropertyAnimation(effect, b"progress")
    anim.setStartValue(0.0)
    anim.setEndValue(1.0)
    anim.setDuration(duration)
    anim.setEasingCurve(QEasingCurve.Type.Linear)
    # Parent the animation to the widget (not the effect) so removing the effect can never
    # destroy the animation object that is still emitting ``finished``.
    group = QSequentialAnimationGroup(widget)
    if delay:
        group.addPause(delay)
    group.addAnimation(anim)

    def _remove() -> None:
        try:
            if widget.graphicsEffect() is effect:
                widget.setGraphicsEffect(None)  # type: ignore[arg-type]
        except RuntimeError:
            pass  # widget already destroyed

    group.finished.connect(lambda: QTimer.singleShot(0, _remove))
    group.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)


def stagger(
    widgets: Iterable[QWidget], step: int = 55, start: int = 0, duration: int = 460
) -> None:
    """Play entrance animations one after another."""
    for i, w in enumerate(widgets):
        enter(w, delay=start + i * step, duration=duration)


class HoverState(QObject):
    """Eased 0..1 hover/press value that triggers a repaint on every step."""

    def __init__(self, widget: QWidget, duration: int = 160) -> None:
        super().__init__(widget)
        self._w = widget
        self.value = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(duration)
        self._anim.setEasingCurve(EASE_OUT)
        self._anim.valueChanged.connect(self._on_value)

    def _on_value(self, v: float) -> None:
        self.value = float(v)
        self._w.update()

    def to(self, target: float) -> None:
        """Ease towards a target value."""
        if reduced_motion():
            self.value = target
            self._w.update()
            return
        self._anim.stop()
        self._anim.setStartValue(self.value)
        self._anim.setEndValue(target)
        self._anim.start()


class Loop(QObject):
    """A looping 0..1 clock that only runs while its widget is visible."""

    ticked = Signal(float)

    def __init__(self, widget: QWidget, duration: int = 1800, ping_pong: bool = False) -> None:
        super().__init__(widget)
        self.value = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(duration)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setLoopCount(-1)
        if ping_pong:
            self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._w = widget
        self._anim.valueChanged.connect(self._on)

    def _on(self, v: float) -> None:
        self.value = float(v)
        self.ticked.emit(self.value)
        self._w.update()

    def start(self) -> None:
        """Start the loop unless motion is reduced."""
        if not reduced_motion() and self._anim.state() != QVariantAnimation.State.Running:
            self._anim.start()

    def stop(self) -> None:
        """Stop the loop."""
        self._anim.stop()

    def running(self) -> bool:
        """Return True while the loop is running."""
        return self._anim.state() == QVariantAnimation.State.Running
