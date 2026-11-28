"""Shared page scaffolding: scrolling content, header, pinned footer bar and entrance animation."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from recoverx.presentation.design import motion
from recoverx.presentation.widgets.core import PageHeader, Segmented, pal, qcolor  # noqa: F401


class FooterBar(QFrame):
    """Pinned action bar with a hairline top border."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(32, 14, 32, 14)
        self.row.setSpacing(12)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.fillRect(self.rect(), qcolor(p.nav, 0.92))
        painter.setPen(QPen(qcolor(p.border), 1))
        painter.drawLine(0, 0, self.width(), 0)


class Page(QWidget):
    """Base class for all pages."""

    def __init__(
        self, title: str, subtitle: str, name: str, description: str, parent: Any = None
    ) -> None:
        super().__init__(parent)
        self.setAccessibleName(name)
        self.setAccessibleDescription(description)
        self._entered = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.viewport().setAutoFillBackground(False)
        self.content = QWidget()
        self.content.setAutoFillBackground(False)
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(36, 30, 36, 28)
        self.content_layout.setSpacing(22)
        self.header = PageHeader(title, subtitle)
        self.content_layout.addWidget(self.header)
        self.scroll_area.setWidget(self.content)
        outer.addWidget(self.scroll_area, 1)
        self.footer: FooterBar | None = None

    def add_footer(self) -> FooterBar:
        """Create the pinned footer bar."""
        self.footer = FooterBar()
        self.layout().addWidget(self.footer)  # type: ignore[union-attr]
        return self.footer

    def play_enter(self) -> None:
        """Stagger the entrance of the page's top-level blocks."""
        blocks = []
        for i in range(self.content_layout.count()):
            item = self.content_layout.itemAt(i)
            w = item.widget() if item else None
            if w is not None and w.isVisibleTo(self):
                blocks.append(w)
        motion.stagger(blocks, step=60, duration=480)
