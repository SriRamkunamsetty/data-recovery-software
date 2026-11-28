"""Recovery results: filter, inspect and select candidates to recover."""

from __future__ import annotations

import logging
from typing import Any

from PySide6.QtCore import QModelIndex, QPersistentModelIndex, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.presentation.design import icons
from recoverx.presentation.device_view import format_size
from recoverx.presentation.pages.base import Page
from recoverx.presentation.status_view import (
    ALL_LABELS,
    CATEGORIES,
    category_of,
    status_label,
    status_tone,
)
from recoverx.presentation.widgets.core import (
    Button,
    Card,
    Chip,
    EmptyState,
    make_label,
    pal,
    qcolor,
    tone_color,
)

logger = logging.getLogger(__name__)

_TONE_ROLE = int(Qt.ItemDataRole.UserRole) + 1


class StatusDelegate(QStyledItemDelegate):
    """Paints a status as a rounded pill (fast even with thousands of rows)."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        if not text:
            return
        color = tone_color(str(index.data(_TONE_ROLE) or "neutral"))
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        f = QFont(option.font)
        f.setPixelSize(11)
        f.setWeight(QFont.Weight.DemiBold)
        painter.setFont(f)
        fm = QFontMetrics(f)
        w = fm.horizontalAdvance(text) + 22
        r: QRect = option.rect
        pill = QRectF(r.left() + 8, r.center().y() - 11, min(w, r.width() - 12), 22)
        path = QPainterPath()
        path.addRoundedRect(pill, 11, 11)
        painter.fillPath(path, qcolor(color, 0.14))
        painter.setPen(QPen(qcolor(color, 0.30), 1))
        painter.drawPath(path)
        painter.setPen(QColor(color))
        painter.drawText(
            pill,
            int(Qt.AlignmentFlag.AlignCenter),
            fm.elidedText(text, Qt.TextElideMode.ElideRight, int(pill.width()) - 14),
        )
        painter.restore()

    def sizeHint(  # noqa: N802
        self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex
    ) -> QSize:
        return QSize(150, 44)


class RecoveryResultsPage(Page):
    """Shows discovered candidates with search, filters and selection."""

    preview_requested = Signal(object)  # RecoveryCandidate
    recovery_requested = Signal(list)  # list[str] (candidate_ids)
    report_requested = Signal()

    def __init__(self, parent: Any = None) -> None:
        super().__init__(
            "Recovery results",
            "Run a scan to see recoverable files here.",
            "Recovery Results Page",
            "View discovered files, filter by filename or status, preview file contents, "
            "and recover files",
            parent,
        )
        self.all_candidates: list[RecoveryCandidate] = []
        self.filtered_candidates: list[RecoveryCandidate] = []
        self._selected_category: str | None = None
        self.summary_subtitle = self.header.subtitle_lbl
        self._build()

    # ------------------------------------------------------------------ build
    def _build(self) -> None:
        self.report_btn = Button("View report", "secondary", "chart", compact=True)
        self.report_btn.clicked.connect(self.report_requested.emit)
        self.header.action_row.addWidget(self.report_btn)

        # filter bar
        bar = Card(padding=14)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search by file name or path…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setAccessibleName("Search files and paths")
        self.search_edit.textChanged.connect(self._apply_filters)
        row.addWidget(self.search_edit, 1)
        self.status_combo = QComboBox()
        self.status_combo.setAccessibleName("Candidate status filter dropdown")
        self.status_combo.addItems(["All statuses", *ALL_LABELS])
        self.status_combo.currentTextChanged.connect(self._apply_filters)
        self.origin_combo = QComboBox()
        self.origin_combo.setAccessibleName("Candidate method filter dropdown")
        self.origin_combo.addItems(["All methods", *[m.value for m in RecoverySourceMethod]])
        self.origin_combo.currentTextChanged.connect(self._apply_filters)
        row.addWidget(self.status_combo)
        row.addWidget(self.origin_combo)
        bar.body.addLayout(row)
        self.chip_row = QHBoxLayout()
        self.chip_row.setSpacing(8)
        self._chips: list[Chip] = []
        bar.body.addLayout(self.chip_row)
        self.content_layout.addWidget(bar)

        body = QHBoxLayout()
        body.setSpacing(16)
        # table
        tc = Card(padding=0)
        tools = QHBoxLayout()
        tools.setContentsMargins(16, 14, 16, 10)
        tools.setSpacing(8)
        for text, fn in (
            ("Select all", self._select_all),
            ("Clear selection", self._deselect_all),
            ("Select structure-validated", self._select_validated_only),
        ):
            b = Button(text, "ghost", compact=True)
            b.clicked.connect(lambda _c=False, f=fn: f())
            tools.addWidget(b)
        tools.addStretch(1)
        tc.body.addLayout(tools)
        self.table_stack = QStackedWidget()
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            ["", "NAME", "PATH / ORIGIN", "SIZE", "TYPE", "STATUS", "METHOD", "ALLOCATION"]
        )
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(44)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setIconSize(QSize(18, 18))
        self.table.setMinimumHeight(360)
        self.table.setItemDelegateForColumn(5, StatusDelegate(self.table))
        hh = self.table.horizontalHeader()
        hh.setStretchLastSection(False)
        hh.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        hh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        for col, width in ((0, 44), (3, 90), (4, 70), (5, 176), (6, 96), (7, 180)):
            self.table.setColumnWidth(col, width)
        hh.setHighlightSections(False)
        self.table.itemChanged.connect(self._on_table_item_changed)
        self.table.cellDoubleClicked.connect(self._on_row_double_clicked)
        self.empty = EmptyState(
            "folder", "No results yet", "Run a scan to see recoverable files here."
        )
        self.table_stack.addWidget(self.table)
        self.table_stack.addWidget(self.empty)
        self.table_stack.setCurrentWidget(self.empty)
        tc.body.addWidget(self.table_stack, 1)
        body.addWidget(tc, 1)
        host = QWidget()
        host.setLayout(body)
        self.content_layout.addWidget(host, 1)
        self.content_layout.addWidget(
            make_label(
                "Statuses describe what was verified about each file. They are not a "
                "recovery chance.",
                "caption",
                wrap=True,
            )
        )

        foot = self.add_footer()
        self.sel_count_lbl = make_label("0 files selected (0 B)", "h3")
        foot.row.addWidget(self.sel_count_lbl, 1)
        self.preview_btn = Button("Preview file", "secondary", "eye")
        self.preview_btn.clicked.connect(self._on_preview_clicked)
        self.recover_btn = Button("Recover selected files", "primary", "download")
        self.recover_btn.setEnabled(False)
        self.recover_btn.clicked.connect(self._on_recover_clicked)
        foot.row.addWidget(self.preview_btn)
        foot.row.addWidget(self.recover_btn)

    # ------------------------------------------------------------------- data
    def set_candidates(self, candidates: list[RecoveryCandidate]) -> None:
        """Populate the table and category tree with discovered candidates."""
        self.all_candidates = candidates
        total = sum(c.size_bytes for c in candidates)
        if candidates:
            self.summary_subtitle.setText(
                f"{len(candidates):,} files found ({format_size(total)}). Select the "
                "ones to recover."
            )
        else:
            self.summary_subtitle.setText("No files were found by this scan.")
            self.empty.set_content(
                "No files found", "Try a Deep scan, or scan a disk image of the device.", "search"
            )
        self._selected_category = None
        self._populate_category_tree()
        self._apply_filters()

    def _populate_category_tree(self) -> None:
        for old_chip in self._chips:
            self.chip_row.removeWidget(old_chip)
            old_chip.hide()
            old_chip.deleteLater()
        self._chips = []
        while self.chip_row.count():
            self.chip_row.takeAt(0)
        counts: dict[str, int] = {}
        for c in self.all_candidates:
            cat = category_of(c.extension)
            counts[cat] = counts.get(cat, 0) + 1
        entries: list[tuple[str, str | None, int]] = [("All files", None, len(self.all_candidates))]
        entries += [(n, n, counts[n]) for n in (*CATEGORIES, "Other") if counts.get(n)]
        for label, key, count in entries:
            chip = Chip(label, count)
            chip.setChecked(key is None)
            chip.clicked.connect(lambda _c=False, k=key, ch=chip: self._on_chip(k, ch))
            self._chips.append(chip)
            self.chip_row.addWidget(chip)
        self.chip_row.addStretch(1)

    def _on_chip(self, key: str | None, chip: Chip) -> None:
        for c in self._chips:
            c.setChecked(c is chip)
        self._selected_category = key
        self._apply_filters()

    def _apply_filters(self, *_args: Any) -> None:
        text = self.search_edit.text().strip().lower()
        status_filter = self.status_combo.currentText()
        method_filter = self.origin_combo.currentText()
        sel = self._selected_category
        out = []
        for c in self.all_candidates:
            if text and text not in c.filename.lower() and text not in c.relative_path.lower():
                continue
            if status_filter != "All statuses" and status_label(c.status) != status_filter:
                continue
            if method_filter != "All methods" and c.source_method.value != method_filter:
                continue
            if sel and category_of(c.extension) != sel:
                continue
            out.append(c)
        self.filtered_candidates = out
        self._update_table()

    def _update_table(self) -> None:
        p = pal()
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.filtered_candidates))
        for row, c in enumerate(self.filtered_candidates):
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk.setCheckState(Qt.CheckState.Unchecked)
            self.table.setItem(row, 0, chk)
            name = QTableWidgetItem(c.filename)
            name.setData(Qt.ItemDataRole.UserRole, c.candidate_id)
            name.setIcon(icons.icon(icons.file_icon_name(c.extension), p.text2, 18))
            self.table.setItem(row, 1, name)
            self.table.setItem(row, 2, QTableWidgetItem(c.relative_path or "/"))
            size = QTableWidgetItem(format_size(c.size_bytes))
            size.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(row, 3, size)
            self.table.setItem(row, 4, QTableWidgetItem(c.extension.upper().lstrip(".") or "BIN"))
            st = QTableWidgetItem(status_label(c.status))
            st.setData(_TONE_ROLE, status_tone(c.status))
            self.table.setItem(row, 5, st)
            self.table.setItem(row, 6, QTableWidgetItem(c.source_method.value))
            self.table.setItem(row, 7, QTableWidgetItem(c.allocation_state.value))
        self.table.blockSignals(False)
        self.table_stack.setCurrentWidget(self.table if self.filtered_candidates else self.empty)
        if self.all_candidates and not self.filtered_candidates:
            self.empty.set_content(
                "No matching files", "Change the search text or filters to see more.", "search"
            )
        self._update_selection_counter()

    # -------------------------------------------------------------- selection
    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if item.column() == 0:
            self._update_selection_counter()

    def _update_selection_counter(self) -> None:
        ids = self._get_selected_candidate_ids()
        by_id = {c.candidate_id: c for c in self.all_candidates}
        total = sum(by_id[i].size_bytes for i in ids if i in by_id)
        self.sel_count_lbl.setText(f"{len(ids):,} files selected ({format_size(total)})")
        self.recover_btn.setEnabled(len(ids) > 0)

    def _set_all(self, state: Qt.CheckState, only: CandidateStatus | None = None) -> None:
        self.table.blockSignals(True)
        for row, c in enumerate(self.filtered_candidates):
            item = self.table.item(row, 0)
            if item:
                on = state == Qt.CheckState.Checked and (only is None or c.status == only)
                item.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
        self.table.blockSignals(False)
        self._update_selection_counter()

    def _select_all(self) -> None:
        self._set_all(Qt.CheckState.Checked)

    def _deselect_all(self) -> None:
        self._set_all(Qt.CheckState.Unchecked)

    def _select_validated_only(self) -> None:
        self._set_all(Qt.CheckState.Checked, CandidateStatus.STRUCTURE_VALIDATED)

    def _get_selected_candidate_ids(self) -> list[str]:
        selected: list[str] = []
        for row in range(self.table.rowCount()):
            chk = self.table.item(row, 0)
            if chk and chk.checkState() == Qt.CheckState.Checked:
                file_item = self.table.item(row, 1)
                cid = file_item.data(Qt.ItemDataRole.UserRole) if file_item else None
                if cid:
                    selected.append(cid)
        return selected

    def _on_row_double_clicked(self, row: int, column: int) -> None:
        if 0 <= row < len(self.filtered_candidates):
            self.preview_requested.emit(self.filtered_candidates[row])

    def _on_preview_clicked(self) -> None:
        rows = self.table.selectedItems()
        if rows and 0 <= rows[0].row() < len(self.filtered_candidates):
            self.preview_requested.emit(self.filtered_candidates[rows[0].row()])
        elif self.filtered_candidates:
            self.preview_requested.emit(self.filtered_candidates[0])

    def _on_recover_clicked(self) -> None:
        ids = self._get_selected_candidate_ids()
        if ids:
            self.recovery_requested.emit(ids)
