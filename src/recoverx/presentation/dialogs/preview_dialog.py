"""Safe, sandboxed file preview dialog with resource limits and failure protection."""

import base64
import logging
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from recoverx.config import AppConfig
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice
from recoverx.presentation.async_util import run_async
from recoverx.presentation.design import icons
from recoverx.presentation.device_view import format_size
from recoverx.presentation.preview.sandbox import PreviewResult, PreviewSandbox
from recoverx.presentation.status_view import status_label, status_tone
from recoverx.presentation.widgets.core import (
    Badge,
    Banner,
    Button,
    Card,
    IconBadge,
    KeyValueGrid,
    Skeleton,
    make_label,
)
from recoverx.services.candidate_reader import read_candidate_preview_bytes

logger = logging.getLogger(__name__)

MAX_PREVIEW_BYTES = AppConfig().max_preview_file_size_bytes


class FilePreviewDialog(QDialog):
    """Untrusted file preview dialog with strict resource limits and process isolation.

    Section 11 of MASTER_PROMPT.md:
    Recovered files are untrusted. Previews run with strict limits in a separate
    subprocess that can be killed. Preview success displays content; failure displays
    'Unverified' with the reason, never crashes or hangs the GUI.
    """

    def __init__(
        self,
        candidate: RecoveryCandidate,
        device: ReadOnlyBlockDevice,
        sandbox: PreviewSandbox | None = None,
        parent: Any = None,
        async_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self.candidate = candidate
        self.verified_candidate = candidate
        self.device = device
        self.sandbox = sandbox or PreviewSandbox()
        self._async = async_load

        self.setWindowTitle(f"Preview - {candidate.filename}")
        self.setAccessibleName("File Preview Dialog")
        self.setAccessibleDescription(
            f"Preview for candidate file {candidate.filename} at offset {candidate.source_offset}"
        )
        self.resize(720, 600)
        self.setMinimumSize(520, 420)

        self._setup_ui()
        self._load_preview()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 24, 26, 20)
        layout.setSpacing(16)

        head = QHBoxLayout()
        head.setSpacing(14)
        head.addWidget(IconBadge(icons.file_icon_name(self.candidate.extension), "primary", 44))
        col = QVBoxLayout()
        col.setSpacing(2)
        title = make_label(self.candidate.filename, "h2", wrap=True)
        title.setAccessibleName("Candidate metadata info")
        col.addWidget(title)
        col.addWidget(
            make_label(
                f"{format_size(self.candidate.size_bytes)}  ·  offset "
                f"0x{self.candidate.source_offset:X}",
                "caption",
            )
        )
        head.addLayout(col, 1)
        head.addWidget(
            Badge(
                status_label(self.candidate.status), status_tone(self.candidate.status), dot=True
            ),
            0,
            Qt.AlignmentFlag.AlignTop,
        )
        layout.addLayout(head)

        card = Card(padding=18)
        self.preview_container = QVBoxLayout()
        self.preview_container.setSpacing(12)
        card.body.addLayout(self.preview_container)
        layout.addWidget(card, 1)
        layout.addWidget(
            make_label(
                "Previews are generated in a separate, time-limited process. Recovered "
                "files are never opened or run.",
                "caption",
                wrap=True,
            )
        )

        row = QHBoxLayout()
        row.addStretch(1)
        self.close_btn = Button("Close", "secondary")
        self.close_btn.setAccessibleName("Close preview button")
        self.close_btn.clicked.connect(self.reject)
        row.addWidget(self.close_btn)
        layout.addLayout(row)

    def _clear_container(self) -> None:
        while self.preview_container.count():
            item = self.preview_container.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.hide()
                w.deleteLater()

    def _load_preview(self) -> None:
        ext = self.candidate.extension.lower()

        if self.candidate.size_bytes == 0:
            self._show_text_message("Empty file (0 bytes). No preview available.")
            return

        ceiling = min(MAX_PREVIEW_BYTES, self.sandbox.max_input_bytes)
        if self.candidate.size_bytes > ceiling:
            self._show_text_message(
                f"Candidate size ({self.candidate.size_bytes:,} bytes) exceeds the preview ceiling "
                f"({ceiling:,} bytes).\n\n"
                "To protect memory and prevent GUI hangs, large previews are restricted.\n"
                "You can recover this file to a separate drive to inspect its complete contents."
            )
            return

        try:
            data = read_candidate_preview_bytes(self.device, self.candidate, ceiling)
        except Exception as exc:
            logger.warning("Failed to read candidate bytes for preview: %s", exc)
            self._show_failure_message(f"Preview failed: Read error ({exc})")
            return

        if self._async:
            self.preview_container.addWidget(Skeleton(120))
            run_async(
                self,
                lambda: self.sandbox.generate_preview(data, ext),
                lambda result, error: self._on_preview_ready(ext, result, error),
            )
        else:
            self._render(ext, self.sandbox.generate_preview(data, ext))

    def _on_preview_ready(self, ext: str, result: Any, error: Exception | None) -> None:
        self._clear_container()
        if error is not None or result is None:
            self._show_failure_message(f"Unverified: {error or 'Preview did not complete'}")
            return
        self._render(ext, result)

    def _render(self, ext: str, result: PreviewResult) -> None:
        self.verified_candidate = self.sandbox.apply_outcome_to_candidate(self.candidate, result)
        if not result.success or result.preview_type == "error":
            self._show_failure_message(
                f"Unverified: {result.error or 'Failed to decode file structure'}"
            )
            return

        # 1. Render Image
        if result.preview_type == "image" and result.image_b64:
            try:
                png_bytes = base64.b64decode(result.image_b64.encode("ascii"))
                pixmap = QPixmap()
                if pixmap.loadFromData(png_bytes) and not pixmap.isNull():
                    img_label = QLabel()
                    img_label.setAccessibleName(f"Image preview of {self.candidate.filename}")
                    img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    img_label.setPixmap(
                        pixmap.scaled(
                            620,
                            380,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    )
                    self.preview_container.addWidget(img_label)
                    w = result.metadata.get("width", pixmap.width())
                    h = result.metadata.get("height", pixmap.height())
                    fmt = result.metadata.get("format", ext.upper())
                    dim = make_label(f"{w} \u00d7 {h} px  ·  {fmt}", "caption")
                    dim.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    self.preview_container.addWidget(dim)
                    exif_fields = [
                        (k.replace("_", " ").title(), str(result.metadata[k]))
                        for k in ("camera_make", "camera_model", "date_time_original")
                        if result.metadata.get(k)
                    ]
                    if exif_fields:
                        exif_grid = KeyValueGrid(2)
                        for label_text, value_text in exif_fields:
                            exif_grid.add(label_text, value_text)
                        self.preview_container.addWidget(exif_grid)
                    return
            except Exception as exc:
                logger.warning("Error rendering base64 image pixmap: %s", exc)

        # 2. Render Text
        if result.preview_type == "text":
            text_edit = QPlainTextEdit()
            text_edit.setAccessibleName(f"Text preview of {self.candidate.filename}")
            text_edit.setReadOnly(True)
            text_edit.setPlainText(result.content)
            text_edit.setMinimumHeight(260)
            self.preview_container.addWidget(text_edit)
            return

        # 3. Render Archive / Office Document Listing (ZIP / OOXML / ODF)
        if result.preview_type in ("archive", "document"):
            doc_type = result.metadata.get("document_type", "Archive")
            total = result.metadata.get("total_entries", 0)
            zip_slip = result.metadata.get("zip_slip_risk", "None")
            self.preview_container.addWidget(make_label(f"{doc_type}  ·  {total} entries", "h3"))
            if zip_slip != "None":
                warn = Banner("bad", "alert")
                warn.set_content("Security risk in archive", str(zip_slip), "bad", "alert")
                self.preview_container.addWidget(warn)
            if result.preview_type == "document" and result.content:
                doc_edit = QPlainTextEdit()
                doc_edit.setAccessibleName(f"Document text preview of {self.candidate.filename}")
                doc_edit.setReadOnly(True)
                doc_edit.setPlainText(result.content)
                doc_edit.setMinimumHeight(180)
                self.preview_container.addWidget(doc_edit)
            if result.entries:
                table = QTableWidget(len(result.entries), 2)
                table.setHorizontalHeaderLabels(["FILENAME", "UNCOMPRESSED SIZE"])
                table.verticalHeader().setVisible(False)
                table.setShowGrid(False)
                table.setMinimumHeight(160 if result.preview_type == "document" else 240)
                table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
                for r, item in enumerate(result.entries):
                    table.setItem(r, 0, QTableWidgetItem(str(item.get("name", ""))))
                    table.setItem(r, 1, QTableWidgetItem(f"{item.get('size', 0):,} B"))
                self.preview_container.addWidget(table)
            return

        # 4. Render SQLite Schema & Sample Rows
        if result.preview_type == "sqlite":
            self.preview_container.addWidget(
                make_label(str(result.metadata.get("format", "SQLite 3 Database")), "h3")
            )
            if result.metadata:
                grid = KeyValueGrid(2)
                for k, v in result.metadata.items():
                    grid.add(k.replace("_", " ").title(), str(v))
                self.preview_container.addWidget(grid)
            if result.entries:
                table = QTableWidget(len(result.entries), 3)
                table.setAccessibleName(f"SQLite tables of {self.candidate.filename}")
                table.setHorizontalHeaderLabels(["TABLE", "ROWS", "COLUMNS"])
                table.verticalHeader().setVisible(False)
                table.setShowGrid(False)
                table.setMinimumHeight(140)
                table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
                sample_lines: list[str] = []
                for r, entry in enumerate(result.entries):
                    tname = str(entry.get("table", ""))
                    rcount = int(entry.get("row_count", 0))
                    cols = [str(c) for c in entry.get("columns", [])]
                    table.setItem(r, 0, QTableWidgetItem(tname))
                    table.setItem(r, 1, QTableWidgetItem(f"{rcount:,}"))
                    table.setItem(r, 2, QTableWidgetItem(", ".join(cols)))
                    rows_data = entry.get("sample_rows", [])
                    if rows_data:
                        sample_lines.append(f"--- {tname} ({rcount:,} rows) ---")
                        sample_lines.append(" | ".join(cols))
                        for row_vals in rows_data:
                            sample_lines.append(" | ".join(str(v) for v in row_vals))
                self.preview_container.addWidget(table)
                if sample_lines:
                    sample_edit = QPlainTextEdit()
                    sample_edit.setAccessibleName(
                        f"SQLite sample rows of {self.candidate.filename}"
                    )
                    sample_edit.setReadOnly(True)
                    sample_edit.setPlainText("\n".join(sample_lines))
                    sample_edit.setMinimumHeight(140)
                    self.preview_container.addWidget(sample_edit)
            return

        # 5. Render PDF Document Summary
        if result.preview_type == "pdf":
            self.preview_container.addWidget(
                make_label(str(result.metadata.get("format", "PDF Document")), "h3")
            )
            if result.metadata:
                grid = KeyValueGrid(2)
                for k, v in result.metadata.items():
                    grid.add(k.replace("_", " ").title(), str(v))
                self.preview_container.addWidget(grid)
            return

        # 6. Render Multimedia / Generic Metadata
        if result.metadata:
            grid = KeyValueGrid(2)
            for k, v in result.metadata.items():
                grid.add(k.replace("_", " ").title(), str(v))
            self.preview_container.addWidget(grid)
            return

        # Generic fallback
        self._show_text_message(
            f"Binary format ({ext or 'unknown'}).\n"
            f"Source Offset: 0x{self.candidate.source_offset:X}\n"
            f"Size: {self.candidate.size_bytes:,} bytes\n"
            f"Status: {status_label(self.candidate.status)}"
        )

    def _show_failure_message(self, message: str) -> None:
        """Display safe failure alert without crashing or hanging."""
        banner = Banner("warn", "alert")
        banner.set_content("Preview not available", message, "warn", "alert")
        banner.setAccessibleName("Preview failure notice")
        self.preview_container.addWidget(banner)

    def _show_text_message(self, message: str) -> None:
        label = make_label(message, "body", wrap=True, selectable=True)
        label.setAccessibleName("Preview information text")
        self.preview_container.addWidget(label)
