"""Theme entry point used by the app shell and the settings page."""

from PySide6.QtWidgets import QApplication

from recoverx.presentation.design.qss import apply_palette


def apply_theme(app: QApplication, theme_name: str = "dark") -> None:
    """Apply the light or dark RecoverX theme to the whole application."""
    apply_palette(app, "light" if theme_name.lower() == "light" else "dark")
