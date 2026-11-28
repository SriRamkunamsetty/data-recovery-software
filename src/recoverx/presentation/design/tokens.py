"""Design tokens: colour palettes, spacing and radii shared by the whole UI."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QColor

S1, S2, S3, S4, S5, S6, S7 = 4, 8, 12, 16, 24, 32, 48
R_SM, R_MD, R_LG = 8, 12, 16


def rgba(hex_color: str, alpha: float) -> str:
    """Return a CSS ``rgba()`` string for a ``#rrggbb`` colour."""
    c = QColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha:.3f})"


def mix(a: str, b: str, t: float) -> QColor:
    """Linear blend of two colours (t=0 gives a, t=1 gives b)."""
    ca, cb = QColor(a), QColor(b)
    return QColor(
        round(ca.red() + (cb.red() - ca.red()) * t),
        round(ca.green() + (cb.green() - ca.green()) * t),
        round(ca.blue() + (cb.blue() - ca.blue()) * t),
    )


@dataclass(frozen=True)
class Palette:
    """A complete colour set for one theme."""

    name: str
    bg: str
    nav: str
    surface: str
    surface2: str
    surface3: str
    border: str
    border_strong: str
    text: str
    text2: str
    text3: str
    primary: str
    primary_hover: str
    on_primary: str
    accent: str
    ok: str
    warn: str
    bad: str
    is_dark: bool

    def tone(self, name: str) -> str:
        """Resolve a semantic tone name to a colour."""
        return {
            "primary": self.primary,
            "accent": self.accent,
            "ok": self.ok,
            "warn": self.warn,
            "bad": self.bad,
            "neutral": self.text3,
        }.get(name, self.text3)


DARK = Palette(
    name="dark",
    bg="#0A0D14",
    nav="#0D111A",
    surface="#111723",
    surface2="#172032",
    surface3="#1E2940",
    border="#222C40",
    border_strong="#2F3C58",
    text="#E8ECF4",
    text2="#A5B0C6",
    text3="#74819A",
    primary="#6C8CFF",
    primary_hover="#869FFF",
    on_primary="#0A0D14",
    accent="#3FD8FF",
    ok="#34D399",
    warn="#F5B544",
    bad="#F26D6D",
    is_dark=True,
)

LIGHT = Palette(
    name="light",
    bg="#F3F5FA",
    nav="#FFFFFF",
    surface="#FFFFFF",
    surface2="#F0F3F9",
    surface3="#E6EBF4",
    border="#E1E6F0",
    border_strong="#C9D1E1",
    text="#0E1424",
    text2="#4A5570",
    text3="#7A86A0",
    primary="#4560E8",
    primary_hover="#3550D6",
    on_primary="#FFFFFF",
    accent="#0A9FC0",
    ok="#0E9F6E",
    warn="#B96F08",
    bad="#D14343",
    is_dark=False,
)

_current: Palette = DARK


def set_palette(name: str) -> Palette:
    """Switch the active palette and return it."""
    global _current
    _current = LIGHT if name == "light" else DARK
    return _current


def palette() -> Palette:
    """Return the active palette."""
    return _current
