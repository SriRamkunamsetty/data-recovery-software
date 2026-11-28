"""Typography: pick installed system fonts so text always renders (no bundled fonts needed)."""

from __future__ import annotations

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

UI_CANDIDATES = (
    "Segoe UI Variable Text",
    "Segoe UI",
    "Inter",
    "SF Pro Text",
    "Noto Sans",
    "DejaVu Sans",
)
DISPLAY_CANDIDATES = ("Segoe UI Variable Display", *UI_CANDIDATES)
MONO_CANDIDATES = (
    "Cascadia Mono",
    "Cascadia Code",
    "JetBrains Mono",
    "Consolas",
    "DejaVu Sans Mono",
    "Courier New",
)


def _pick(candidates: tuple[str, ...]) -> str:
    families = set(QFontDatabase.families())
    for name in candidates:
        if name in families:
            return name
    return candidates[-1]


def ui_family() -> str:
    """Return the best installed UI font family."""
    return _pick(UI_CANDIDATES)


def display_family() -> str:
    """Return the best installed display (headline) font family."""
    return _pick(DISPLAY_CANDIDATES)


def mono_family() -> str:
    """Return the best installed monospace font family."""
    return _pick(MONO_CANDIDATES)


def configure_fonts(app: QApplication) -> None:
    """Install the application default font."""
    font = QFont(ui_family())
    font.setPixelSize(13)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    app.setFont(font)
