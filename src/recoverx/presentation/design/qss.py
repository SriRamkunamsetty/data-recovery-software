"""Application stylesheet generated from the design tokens.

Key rules that keep the UI clean:
* Only top-level windows and containers get a background. ``QWidget`` itself never does,
  so labels never render as boxes.
* Variants use dynamic property selectors (``QLabel[role="title"]``), which Qt supports,
  instead of CSS-style class selectors, which it does not.
"""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from string import Template

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QApplication

from recoverx.presentation.design import fonts, tokens
from recoverx.presentation.design.tokens import Palette, rgba

_QSS = Template(
    """
* { outline: 0; }
QWidget { color: $text; }
QMainWindow, QDialog, QMessageBox, QProgressDialog { background: $bg; }
QLabel { background: transparent; }
QToolTip { background: $surface3; color: $text; border: 1px solid $border_strong;
           border-radius: 8px; padding: 6px 10px; }
QAbstractScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }

QLabel[role="title"]    { font-family: "$display"; font-size: 26px; font-weight: 700; color: $text; }
QLabel[role="subtitle"] { font-size: 14px; color: $text2; }
QLabel[role="h2"]       { font-family: "$display"; font-size: 16px; font-weight: 600; color: $text; }
QLabel[role="h3"]       { font-size: 14px; font-weight: 600; color: $text; }
QLabel[role="body"]     { font-size: 13px; color: $text2; }
QLabel[role="caption"]  { font-size: 12px; color: $text3; }
QLabel[role="eyebrow"]  { font-size: 11px; font-weight: 600; color: $text3; }
QLabel[role="mono"]     { font-family: "$mono"; font-size: 12px; color: $text2; }
QLabel[role="kpi"]      { font-family: "$display"; font-size: 28px; font-weight: 700; color: $text; }
QLabel[role="metric"]   { font-family: "$display"; font-size: 20px; font-weight: 700; color: $text; }
QLabel[role="value"]    { font-size: 13px; color: $text; }
QLabel[role="ok"]       { color: $ok; font-weight: 600; }
QLabel[role="warn"]     { color: $warn; font-weight: 600; }
QLabel[role="bad"]      { color: $bad; font-weight: 600; }

QPushButton { background: $surface2; color: $text; border: 1px solid $border;
              border-radius: 10px; padding: 8px 16px; font-weight: 600; min-height: 20px; }
QPushButton:hover { background: $surface3; border-color: $border_strong; }
QPushButton:pressed { background: $surface2; }
QPushButton:disabled { color: $text3; background: $surface; border-color: $border; }
QPushButton:default { background: $primary; color: $on_primary; border-color: $primary; }

QLineEdit, QSpinBox, QDoubleSpinBox { background: $surface; color: $text; border: 1px solid $border;
    border-radius: 10px; padding: 8px 12px; selection-background-color: $primary_soft;
    selection-color: $text; min-height: 20px; }
QLineEdit:hover, QSpinBox:hover { border-color: $border_strong; }
QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border-color: $primary; }
QLineEdit:disabled { color: $text3; }

QComboBox { background: $surface; color: $text; border: 1px solid $border; border-radius: 10px;
    padding: 7px 34px 7px 12px; min-height: 20px; }
QComboBox:hover { border-color: $border_strong; }
QComboBox::drop-down { border: none; width: 30px; subcontrol-origin: padding;
    subcontrol-position: center right; }
QComboBox::down-arrow { image: url("$arrow"); width: 14px; height: 14px; }
QComboBox QAbstractItemView { background: $surface2; color: $text; border: 1px solid $border_strong;
    border-radius: 10px; padding: 4px; selection-background-color: $primary_soft;
    selection-color: $text; outline: 0; }

QCheckBox, QRadioButton { spacing: 10px; background: transparent; }
QCheckBox::indicator { width: 18px; height: 18px; border-radius: 6px;
    border: 1.5px solid $border_strong; background: $surface; }
QCheckBox::indicator:hover { border-color: $primary; }
QCheckBox::indicator:checked { background: $primary; border-color: $primary; image: url("$check"); }
QRadioButton::indicator { width: 18px; height: 18px; border-radius: 10px;
    border: 1.5px solid $border_strong; background: $surface; }
QRadioButton::indicator:checked { border: 5px solid $primary; background: $on_primary; }

QTableView, QTableWidget, QTreeView, QTreeWidget, QListWidget { background: transparent; color: $text;
    border: none; gridline-color: transparent; alternate-background-color: $row_alt;
    selection-background-color: $primary_soft; selection-color: $text; }
QTableView::item, QTreeView::item { padding: 6px 10px; border: none; }
QTableView::item:hover, QTreeView::item:hover, QListWidget::item:hover { background: $hover; }
QTableView::item:selected, QTreeView::item:selected, QListWidget::item:selected {
    background: $primary_soft; color: $text; }
QTreeView::branch { image: none; border-image: none; }
QTableView::indicator { width: 18px; height: 18px; border-radius: 6px;
    border: 1.5px solid $border_strong; background: $surface; }
QTableView::indicator:hover { border-color: $primary; }
QTableView::indicator:checked { background: $primary; border-color: $primary; image: url("$check"); }
QHeaderView { background: transparent; }
QHeaderView::section { background: $surface; color: $text3; font-size: 11px; font-weight: 600;
    padding: 10px 12px; border: none; border-bottom: 1px solid $border; }
QTableCornerButton::section { background: $surface; border: none; }

QTextEdit, QPlainTextEdit { background: $bg; color: $text2; border: 1px solid $border;
    border-radius: 12px; padding: 10px; font-family: "$mono"; font-size: 12px;
    selection-background-color: $primary_soft; }

QProgressBar { background: $surface3; border: none; border-radius: 4px; min-height: 8px;
    max-height: 8px; text-align: center; color: transparent; }
QProgressBar::chunk { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 $primary,stop:1 $accent);
    border-radius: 4px; }

QScrollBar:vertical { background: transparent; width: 12px; margin: 2px; }
QScrollBar::handle:vertical { background: $border_strong; border-radius: 4px; min-height: 36px; }
QScrollBar::handle:vertical:hover { background: $text3; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 2px; }
QScrollBar::handle:horizontal { background: $border_strong; border-radius: 4px; min-width: 36px; }
QScrollBar::handle:horizontal:hover { background: $text3; }
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {
    background: none; border: none; width: 0; height: 0; }

QMenu { background: $surface2; border: 1px solid $border_strong; border-radius: 10px; padding: 6px; }
QMenu::item { padding: 8px 18px; border-radius: 6px; }
QMenu::item:selected { background: $primary_soft; }
QSplitter::handle { background: transparent; }
QStatusBar { background: $nav; color: $text3; border-top: 1px solid $border; }
QStatusBar::item { border: none; }
"""
)


def _asset_dir(p: Palette) -> Path:
    key = hashlib.sha1(f"{p.name}{p.primary}{p.on_primary}{p.text2}".encode()).hexdigest()[:8]
    d = Path(tempfile.gettempdir()) / "recoverx_ui_assets" / f"{p.name}_{key}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _make_assets(p: Palette) -> tuple[str, str]:
    """Render the small PNG glyphs used by checkboxes and combo boxes; return their paths."""
    d = _asset_dir(p)
    check, arrow = d / "check.png", d / "arrow.png"
    size = 36
    if not check.exists():
        px = QPixmap(size, size)
        px.fill(Qt.GlobalColor.transparent)
        g = QPainter(px)
        g.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(p.on_primary), 4.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        g.setPen(pen)
        g.drawPolyline([QPointF(9, 19), QPointF(15.5, 25), QPointF(27, 11)])
        g.end()
        px.save(str(check))
    if not arrow.exists():
        px = QPixmap(size, size)
        px.fill(Qt.GlobalColor.transparent)
        g = QPainter(px)
        g.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(p.text2), 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        g.setPen(pen)
        g.drawPolyline([QPointF(9, 14), QPointF(18, 23), QPointF(27, 14)])
        g.end()
        px.save(str(arrow))
    return check.as_posix(), arrow.as_posix()


def build_stylesheet(p: Palette) -> str:
    """Return the full application stylesheet for a palette."""
    check, arrow = _make_assets(p)
    return _QSS.substitute(
        text=p.text,
        text2=p.text2,
        text3=p.text3,
        bg=p.bg,
        nav=p.nav,
        surface=p.surface,
        surface2=p.surface2,
        surface3=p.surface3,
        border=p.border,
        border_strong=p.border_strong,
        primary=p.primary,
        primary_hover=p.primary_hover,
        on_primary=p.on_primary,
        accent=p.accent,
        ok=p.ok,
        warn=p.warn,
        bad=p.bad,
        primary_soft=rgba(p.primary, 0.20),
        hover=rgba(p.text, 0.045),
        row_alt=rgba(p.text, 0.02),
        ui=fonts.ui_family(),
        display=fonts.display_family(),
        mono=fonts.mono_family(),
        check=check,
        arrow=arrow,
    )


def _qpalette(p: Palette) -> QPalette:
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(p.bg))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(p.text))
    pal.setColor(QPalette.ColorRole.Base, QColor(p.surface))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(p.surface2))
    pal.setColor(QPalette.ColorRole.Text, QColor(p.text))
    pal.setColor(QPalette.ColorRole.Button, QColor(p.surface2))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(p.text))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(p.surface3))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(p.text))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(p.primary))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor(p.on_primary))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(p.text3))
    return pal


def apply_palette(app: QApplication, name: str) -> Palette:
    """Activate a palette: set tokens, QPalette and the stylesheet."""
    p = tokens.set_palette(name)
    app.setStyle("Fusion")
    app.setPalette(_qpalette(p))
    app.setStyleSheet(build_stylesheet(p))
    return p
