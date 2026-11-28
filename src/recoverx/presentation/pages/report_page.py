"""Session report: overview, file-type breakdown and what the report does and does not record."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QMessageBox, QVBoxLayout, QWidget

from recoverx.domain.enums import RecoverySourceMethod
from recoverx.domain.recovery import RecoveryResult
from recoverx.domain.session import DeviceTriageResult
from recoverx.presentation.device_view import format_size
from recoverx.presentation.pages.base import Page
from recoverx.presentation.status_view import CATEGORIES, category_of
from recoverx.presentation.widgets.core import (
    Button,
    Card,
    EmptyState,
    IconView,
    KeyValueGrid,
    make_label,
    qcolor,
)
from recoverx.presentation.widgets.viz import Donut
from recoverx.services.report_service import ForensicReportData, ReportService
from recoverx.services.session_service import SessionService

logger = logging.getLogger(__name__)


class _ColorDot(QWidget):
    def __init__(self, index: int) -> None:
        super().__init__()
        self._index = index
        self.setFixedSize(12, 12)

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qcolor(Donut.color_for(self._index)))
        p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 3, 3)


class RecoveryReportPage(Page):
    """Report page with JSON and HTML export."""

    back_to_dashboard = Signal()

    def __init__(
        self, session_service: SessionService, report_service: ReportService, parent: Any = None
    ):
        super().__init__(
            "Session report",
            "Run or open a session to see its report here.",
            "Recovery Report Page",
            "View recovery session report details and export reports in JSON and HTML formats",
            parent,
        )
        self.session_service = session_service
        self.report_service = report_service
        self.current_session_id = ""
        self.current_report_data: ForensicReportData | None = None
        self.subtitle = self.header.subtitle_lbl
        self._build()

    def _build(self) -> None:
        self.json_btn = Button("Export JSON", "secondary", "download", compact=True)
        self.html_btn = Button("Export HTML", "primary", "file-text", compact=True)
        self.json_btn.clicked.connect(self._export_json)
        self.html_btn.clicked.connect(self._export_html)
        self.header.action_row.addWidget(self.json_btn)
        self.header.action_row.addWidget(self.html_btn)

        ov = Card(padding=22)
        ov.body.setSpacing(16)
        ov.body.addWidget(make_label("Session overview", "h2"))
        grid = KeyValueGrid(3)
        self.session_lbl = grid.add("Session ID", "—", mono=True)
        self.created_lbl = grid.add("Generated")
        self.device_lbl = grid.add("Source")
        self.duration_lbl = grid.add("Scan duration")
        self.candidates_lbl = grid.add("Candidates found")
        self.recovered_bytes_lbl = grid.add("Total candidate size")
        self.triage_lbl = grid.add("Health check")
        self.methods_lbl = grid.add("Methods used")
        self.fingerprint_lbl = grid.add("Sector 0 SHA-256 (at session start)", "-", mono=True)
        self.recovered_files_lbl = grid.add("Files recovered", "—")
        self.bad_sectors_lbl = grid.add("Unreadable sectors", "0")
        self.post_hash_lbl = grid.add("Sector 0 SHA-256 (post-scan)", "—", mono=True)
        ov.body.addWidget(grid)
        self.content_layout.addWidget(ov)

        row = QHBoxLayout()
        row.setSpacing(16)
        chart = Card(padding=22)
        chart.body.addWidget(make_label("Files by type", "h2"))
        crow = QHBoxLayout()
        crow.setSpacing(24)
        self.donut_widget = Donut()
        self.donut_widget.setFixedSize(190, 190)
        crow.addWidget(self.donut_widget, 0, Qt.AlignmentFlag.AlignVCenter)
        self.legend_layout = QVBoxLayout()
        self.legend_layout.setSpacing(10)
        crow.addLayout(self.legend_layout, 1)
        chart.body.addLayout(crow)
        self.chart_empty = EmptyState(
            "chart",
            "No candidates in this session",
            "Nothing was found, so there is nothing to chart.",
        )
        chart.body.addWidget(self.chart_empty)
        self.chart_empty.hide()
        row.addWidget(chart, 1)

        rec = Card(padding=22)
        rec.body.setSpacing(14)
        rec.body.addWidget(make_label("What this report records", "h2"))
        for icon, tone, title, text in (
            (
                "check",
                "ok",
                "Source identity",
                "Device identity and the SHA-256 of sector 0 were recorded when the "
                "session started.",
            ),
            (
                "check",
                "ok",
                "Read-only access",
                "RecoverX has no code path that writes to a source device.",
            ),
            (
                "check",
                "ok",
                "Candidates and statuses",
                "Every candidate is listed with its method, offset and verification status.",
            ),
            (
                "check",
                "ok",
                "Recovered files & post-scan check",
                "Per-file recovery outcomes, unreadable sector counts, and post-scan sector 0 "
                "verification hashes are included when recorded in the active session.",
            ),
        ):
            r = QHBoxLayout()
            r.setSpacing(12)
            r.addWidget(IconView(icon, tone, 18), 0, Qt.AlignmentFlag.AlignTop)
            c = QVBoxLayout()
            c.setSpacing(1)
            c.addWidget(make_label(title, "h3"))
            c.addWidget(make_label(text, "caption", wrap=True))
            r.addLayout(c, 1)
            rec.body.addLayout(r)
        row.addWidget(rec, 1)
        row.setAlignment(Qt.AlignmentFlag.AlignTop)
        host = QWidget()
        host.setLayout(row)
        self.content_layout.addWidget(host)
        self.content_layout.addStretch(1)

        foot = self.add_footer()
        foot.row.addStretch(1)
        back = Button("Back to dashboard", "secondary", "arrow-left")
        back.clicked.connect(self.back_to_dashboard.emit)
        foot.row.addWidget(back)

    # ----------------------------------------------------------------- legend
    def _build_legend_items(self, data: dict[str, int]) -> None:
        while self.legend_layout.count():
            item = self.legend_layout.takeAt(0)
            w = item.widget() if item else None
            if w is not None:
                w.deleteLater()
        total = sum(data.values())
        has = total > 0
        self.donut_widget.setVisible(has)
        self.chart_empty.setVisible(not has)
        if not has:
            return
        for i, (name, count) in enumerate(data.items()):
            if count == 0:
                continue
            r = QHBoxLayout()
            r.setSpacing(10)
            r.addWidget(_ColorDot(i))
            r.addWidget(make_label(name, "value"), 1)
            r.addWidget(make_label(f"{count:,}  ({count / total * 100:.1f}%)", "mono"))
            holder = QWidget()
            holder.setLayout(r)
            self.legend_layout.addWidget(holder)

    # ------------------------------------------------------------------- data
    def load_session(
        self,
        session_id: str,
        recovery_results: list[RecoveryResult] | None = None,
        post_scan_sector0_hash: str = "",
        bad_sectors_count: int = 0,
    ) -> None:
        """Load a session and show its report from persisted + active-session telemetry."""
        self.current_session_id = session_id
        results = list(recovery_results) if recovery_results else []
        try:
            session = self.session_service.get_session(session_id)
            if not session:
                return
            candidates = self.session_service.candidate_repo.get_by_session(session_id)
            partitions = self.session_service.partition_repo.get_by_session(session_id)
            triage = DeviceTriageResult(
                status=session.triage_status,
                explanation=session.triage_notes or "Historical recovery session",
                recommended_action="Recovered candidate files",
                can_scan=True,
                recommend_imaging=False,
            )
            has_metadata = any(
                c.source_method in (RecoverySourceMethod.METADATA, RecoverySourceMethod.BOTH)
                for c in candidates
            )
            has_carving = any(
                c.source_method
                in (
                    RecoverySourceMethod.CARVED,
                    RecoverySourceMethod.CARVING,
                    RecoverySourceMethod.BOTH,
                )
                for c in candidates
            )
            has_reassembled = any(
                c.source_method == RecoverySourceMethod.REASSEMBLED for c in candidates
            )
            carving_executed = has_carving or has_reassembled
            report = ForensicReportData(
                report_id=f"rep_{session_id}_{int(time.time())}",
                session_id=session_id,
                generated_at=time.time(),
                source_identity=session.source_identity,
                triage_result=triage,
                partitions=partitions,
                candidates=candidates,
                recovery_results=results,
                scan_duration_seconds=max(0.0, session.updated_at - session.created_at),
                carving_executed=carving_executed,
                post_scan_sector0_hash=post_scan_sector0_hash,
                bad_sectors_count=max(0, int(bad_sectors_count)),
            )
            self.current_report_data = report
            self.subtitle.setText(f"Session {session_id}")
            self.session_lbl.setText(report.session_id)
            self.created_lbl.setText(
                time.strftime("%B %d, %Y, %H:%M:%S UTC", time.gmtime(report.generated_at))
            )
            ident = report.source_identity
            self.device_lbl.setText(
                f"{ident.vendor} {ident.product}".strip() or session.source_path
            )
            h = ident.sector0_hash or ""
            self.fingerprint_lbl.setText(
                f"{h[:20]}…{h[-8:]}" if len(h) > 32 else (h or "Not recorded")
            )
            self.fingerprint_lbl.setToolTip(h)
            ph = post_scan_sector0_hash or ""
            self.post_hash_lbl.setText(
                f"{ph[:20]}…{ph[-8:]}" if len(ph) > 32 else (ph or "Not recorded")
            )
            self.post_hash_lbl.setToolTip(ph)
            self.duration_lbl.setText(f"{report.scan_duration_seconds:.0f} s")
            self.candidates_lbl.setText(f"{len(candidates):,} candidates")
            self.recovered_bytes_lbl.setText(format_size(sum(c.size_bytes for c in candidates)))
            if results:
                ok_count = sum(1 for r in results if r.is_successful)
                ok_bytes = sum(r.bytes_written for r in results if r.is_successful)
                self.recovered_files_lbl.setText(
                    f"{ok_count:,} / {len(results):,} ({format_size(ok_bytes)})"
                )
            else:
                self.recovered_files_lbl.setText("0 (not extracted)")
            self.bad_sectors_lbl.setText(f"{report.bad_sectors_count:,}")
            self.triage_lbl.setText(session.triage_status.value)
            methods: list[str] = []
            if has_metadata or not carving_executed:
                methods.append("Filesystem metadata")
            if has_carving:
                methods.append("Signature carving")
            if has_reassembled:
                methods.append("Bi-fragment reassembly")
            self.methods_lbl.setText(" + ".join(methods))
            counts = dict.fromkeys((*CATEGORIES, "Other"), 0)
            for c in candidates:
                counts[category_of(c.extension)] += 1
            self.donut_widget.set_data(counts)
            self._build_legend_items(counts)
        except Exception as exc:
            logger.exception("Failed to load report: %s", exc)
            self.session_lbl.setText(session_id)
            self.created_lbl.setText("Error loading report")
            self.device_lbl.setText(str(exc))

    # ----------------------------------------------------------------- export
    def _notify(self, text: str, tone: str = "ok") -> None:
        toasts = getattr(self.window(), "toasts", None)
        if toasts is not None:
            toasts.notify(text, tone, "check" if tone == "ok" else "alert")
        else:
            QMessageBox.information(self, "Export", text)

    def _export(self, kind: str) -> None:
        if not self.current_report_data:
            QMessageBox.warning(self, "No session", "No session is loaded to export.")
            return
        ext, flt = (
            ("json", "JSON Reports (*.json)")
            if kind == "JSON"
            else ("html", "HTML Documents (*.html)")
        )
        path, _ = QFileDialog.getSaveFileName(
            self, f"Export {kind} report", f"recoverx_report_{self.current_session_id}.{ext}", flt
        )
        if not path:
            return
        try:
            if kind == "JSON":
                self.report_service.export_json(self.current_report_data, Path(path))
            else:
                self.report_service.export_html(self.current_report_data, Path(path))
            self._notify(f"{kind} report saved to {path}")
        except Exception as exc:
            QMessageBox.critical(self, "Export failed", f"Failed to export {kind} report:\n{exc}")

    def _export_json(self) -> None:
        self._export("JSON")

    def _export_html(self) -> None:
        self._export("HTML")
