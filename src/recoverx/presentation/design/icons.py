"""Vector icon set (24x24 stroke icons) rendered at any size and colour via QtSvg."""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_P = {
    "home": '<path d="M3 11l9-8 9 8v10a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"/>',
    "drive": (
        '<path d="M3 14l2.6-8A2 2 0 0 1 7.5 4.6h9a2 2 0 0 1 1.9 1.4L21 14"/>'
        '<rect x="3" y="14" width="18" height="6" rx="2"/><path d="M7 17h.01M11 17h.01"/>'
    ),
    "sliders": (
        '<path d="M4 6h8M18 6h2M4 12h2M12 12h8M4 18h10M20 18h0"/>'
        '<circle cx="15" cy="6" r="2.2"/><circle cx="9" cy="12" r="2.2"/>'
        '<circle cx="17" cy="18" r="2.2"/>'
    ),
    "activity": '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    "folder": (
        '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>'
    ),
    "file": '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
    "file-text": (
        '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/>'
        '<path d="M14 3v5h5M9 13h6M9 17h6"/>'
    ),
    "settings": (
        '<circle cx="12" cy="12" r="3.2"/><circle cx="12" cy="12" r="7.5"/>'
        '<path d="M12 2v2.5M12 19.5V22M2 12h2.5M19.5 12H22M5 5l1.8 1.8M17.2 17.2L19 19M19 5l-1.8 1.8M6.8 17.2L5 19"/>'
    ),
    "shield": '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M9 12l2 2 4-4"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="M20.5 20.5l-4.7-4.7"/>',
    "refresh": '<path d="M20 11a8 8 0 0 0-14.5-4M4 4v4h4M4 13a8 8 0 0 0 14.5 4M20 20v-4h-4"/>',
    "play": '<path d="M7 4.5l12 7.5-12 7.5z"/>',
    "pause": '<path d="M8 5v14M16 5v14"/>',
    "x": '<path d="M6 6l12 12M18 6L6 18"/>',
    "arrow-right": '<path d="M5 12h14M13 6l6 6-6 6"/>',
    "arrow-left": '<path d="M19 12H5M11 6l-6 6 6 6"/>',
    "check": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "alert": '<path d="M12 3.5l10 17.5H2z"/><path d="M12 10v5M12 18h.01"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
    "image": (
        '<rect x="3" y="4.5" width="18" height="15" rx="2"/>'
        '<path d="M3 16l5-5 4 4 3-3 6 6M8.5 9.5h.01"/>'
    ),
    "video": '<rect x="3" y="6" width="12" height="12" rx="2"/><path d="M15 10l6-3v10l-6-3"/>',
    "archive": '<rect x="3" y="4.5" width="18" height="4.5" rx="1"/><path d="M5 9v10h14V9M10 13h4"/>',
    "sdcard": (
        '<path d="M8 3h8l3 3v14a1 1 0 0 1-1 1H8a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/>'
        '<path d="M10 6v3M13 6v3"/>'
    ),
    "lock": '<rect x="5.5" y="11" width="13" height="9.5" rx="2"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
    "cpu": (
        '<rect x="7" y="7" width="10" height="10" rx="1.5"/>'
        '<path d="M10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4"/>'
    ),
    "layers": '<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5"/>',
    "bolt": '<path d="M13 2L4 14h7l-1 8 9-12h-7z"/>',
    "scan": (
        '<path d="M4 8V5a1 1 0 0 1 1-1h3M16 4h3a1 1 0 0 1 1 1v3M20 16v3a1 1 0 0 1-1 1h-3M8 20H5a1 1 0 0 1-1-1v-3"/>'
        '<path d="M4 12h16"/>'
    ),
    "download": '<path d="M12 4v11M7 11l5 5 5-5M4 20h16"/>',
    "eye": (
        '<path d="M2 12s4-7 10-7 10 7 10 7-4 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>'
    ),
    "chart": '<path d="M4 20V11M10 20V4M16 20v-6M22 20H2"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "sun": (
        '<circle cx="12" cy="12" r="4"/>'
        '<path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M19.1 4.9l-1.4 1.4M6.3 17.7l-1.4 1.4"/>'
    ),
    "moon": '<path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/>',
    "disk": (
        '<path d="M5 3h11l4 4v13a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/>'
        '<path d="M8 3v5h7V3M8 21v-7h8v7"/>'
    ),
    "terminal": '<rect x="3" y="4.5" width="18" height="15" rx="2"/><path d="M7 10l3 2-3 2M12 15h5"/>',
    "chevron-down": '<path d="M6 9l6 6 6-6"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "folder-open": (
        '<path d="M3 8V6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v1"/>'
        '<path d="M3 10h19l-2.2 8.2a2 2 0 0 1-1.9 1.5H5a2 2 0 0 1-2-2z"/>'
    ),
    "history": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 8v4l3 2"/>',
    "list": '<path d="M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01"/>',
    "image-file": '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M8 17l3-3 2 2 2-2 2 3"/>',
    "music": '<path d="M9 18V5l11-2v13"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="17.5" cy="16" r="2.5"/>',
}


def _svg(name: str, color: str, stroke: float) -> bytes:
    body = _P.get(name, _P["file"])
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color}" stroke-width="{stroke}" stroke-linecap="round" '
        f'stroke-linejoin="round">{body}</svg>'
    ).encode()


@lru_cache(maxsize=512)
def _render(name: str, color: str, size: int, dpr: float, stroke: float) -> QPixmap:
    px = QPixmap(int(size * dpr), int(size * dpr))
    px.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(_svg(name, color, stroke)))
    painter = QPainter(px)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, size * dpr, size * dpr))
    painter.end()
    px.setDevicePixelRatio(dpr)
    return px


def pixmap(name: str, color: str, size: int = 20, dpr: float = 2.0, stroke: float = 1.8) -> QPixmap:
    """Render the named icon to a pixmap."""
    return _render(name, color, size, dpr, stroke)


def icon(name: str, color: str, size: int = 20, stroke: float = 1.8) -> QIcon:
    """Build a QIcon for the named icon."""
    return QIcon(pixmap(name, color, size, 2.0, stroke))


def has_icon(name: str) -> bool:
    """Return True when the icon name exists."""
    return name in _P


def file_icon_name(extension: str) -> str:
    """Pick a sensible icon for a file extension."""
    ext = extension.lower().lstrip(".")
    if ext in {
        "jpg",
        "jpeg",
        "png",
        "gif",
        "bmp",
        "tif",
        "tiff",
        "heic",
        "cr2",
        "nef",
        "arw",
        "dng",
    }:
        return "image"
    if ext in {"mp4", "mov", "avi", "mkv", "wmv"}:
        return "video"
    if ext in {"zip", "rar", "7z", "gz", "tar"}:
        return "archive"
    if ext in {"mp3", "wav"}:
        return "music"
    if ext in {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "rtf"}:
        return "file-text"
    return "file"
