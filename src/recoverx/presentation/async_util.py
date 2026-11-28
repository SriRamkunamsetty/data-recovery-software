"""Tiny helper to run blocking work off the UI thread and deliver the result back safely."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal


class _Emitter(QObject):
    done = Signal(object, object)  # result, error


class _Task(QRunnable):
    def __init__(self, fn: Callable[[], Any], emitter: _Emitter) -> None:
        super().__init__()
        self._fn, self._emitter = fn, emitter
        self.setAutoDelete(True)

    def run(self) -> None:
        result: Any = None
        error: Exception | None = None
        try:
            result = self._fn()
        except Exception as exc:
            error = exc
        # The owner may have been destroyed while the task was running.
        with contextlib.suppress(RuntimeError):
            self._emitter.done.emit(result, error)


def run_async(
    owner: QObject, fn: Callable[[], Any], callback: Callable[[Any, Exception | None], None]
) -> None:
    """Run ``fn`` in the global thread pool; ``callback(result, error)`` runs on the UI thread."""
    emitter = _Emitter(owner)
    emitter.done.connect(callback)
    QThreadPool.globalInstance().start(_Task(fn, emitter))
