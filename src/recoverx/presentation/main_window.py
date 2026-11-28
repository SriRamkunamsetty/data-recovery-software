"""Main window shell: brand sidebar, animated navigation, page stack and worker orchestration."""

import contextlib
import logging
import tempfile
from pathlib import Path
from typing import Any

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QCloseEvent, QColor, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.session import RecoverySession
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice
from recoverx.infrastructure.storage.resolver import VolumeIdentityResolver
from recoverx.presentation.demo import create_demo_fat16_image
from recoverx.presentation.design import motion
from recoverx.presentation.dialogs.destination_dialog import RecoveryDestinationDialog
from recoverx.presentation.dialogs.preview_dialog import FilePreviewDialog
from recoverx.presentation.pages.dashboard_page import DashboardPage
from recoverx.presentation.pages.device_page import DeviceSelectionPage
from recoverx.presentation.pages.report_page import RecoveryReportPage
from recoverx.presentation.pages.results_page import RecoveryResultsPage
from recoverx.presentation.pages.scan_config_page import ScanConfigurationPage
from recoverx.presentation.pages.scan_progress_page import ScanProgressPage
from recoverx.presentation.pages.settings_page import SettingsPage
from recoverx.presentation.widgets.core import Banner, StatusDot, ToastHost, make_label, pal, qcolor
from recoverx.presentation.widgets.nav import BrandMark, NavRail, brand_icon
from recoverx.presentation.workers import RecoveryWorker, ScanWorker
from recoverx.services.device_triage_service import DeviceTriageService
from recoverx.services.report_service import ReportService
from recoverx.services.session_service import SessionService

logger = logging.getLogger(__name__)


class Canvas(QWidget):
    """Window background with a soft ambient glow."""

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(p.bg))
        g = QRadialGradient(
            QPointF(self.width() * 0.92, -self.height() * 0.05), self.width() * 0.55
        )
        g.setColorAt(0.0, qcolor(p.primary, 0.10 if p.is_dark else 0.07))
        g.setColorAt(1.0, qcolor(p.primary, 0.0))
        painter.fillRect(self.rect(), g)
        g2 = QRadialGradient(
            QPointF(self.width() * 0.25, self.height() * 1.05), self.width() * 0.45
        )
        g2.setColorAt(0.0, qcolor(p.accent, 0.05 if p.is_dark else 0.04))
        g2.setColorAt(1.0, qcolor(p.accent, 0.0))
        painter.fillRect(self.rect(), g2)


class SidebarFrame(QFrame):
    """Sidebar surface with a hairline right border."""

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        p = pal()
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(p.nav))
        painter.setPen(QPen(QColor(p.border), 1))
        painter.drawLine(self.width() - 1, 0, self.width() - 1, self.height())


class FadeStack(QStackedWidget):
    """Page stack that plays an entrance animation whenever the page changes."""

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        changed = index != self.currentIndex()
        super().setCurrentIndex(index)
        page = self.widget(index)
        if changed and page is not None:
            enter = getattr(page, "play_enter", None)
            if callable(enter):
                enter()
            else:
                motion.enter(page)


class MainWindow(QMainWindow):
    """Main application shell coordinating pages, workers, and safety constraints.

    Section 14 of MASTER_PROMPT.md:
    Asynchronous architecture: scans and recovery run in QThread workers with signals/slots.
    UI never freezes and never touches devices directly from UI threads.
    """

    def __init__(
        self,
        session_service: SessionService,
        triage_service: DeviceTriageService,
        report_service: ReportService,
        resolver: VolumeIdentityResolver,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self.session_service = session_service
        self.triage_service = triage_service
        self.report_service = report_service
        self.resolver = resolver

        self.current_session: RecoverySession | None = None
        self.current_device: ReadOnlyBlockDevice | None = None
        self.current_source_path: str = ""

        self.active_scan_worker: ScanWorker | None = None
        self.active_recovery_worker: RecoveryWorker | None = None
        self._demo_temp_dir: tempfile.TemporaryDirectory[str] | None = None

        self.setWindowTitle("RecoverX")
        self.setWindowIcon(brand_icon())
        self.resize(1280, 800)
        self.setMinimumSize(1040, 680)
        self.setAccessibleName("RecoverX Main Window")

        self._setup_ui()
        self._connect_signals()

    def _setup_ui(self) -> None:
        central = Canvas()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ----- sidebar
        sidebar = SidebarFrame()
        sidebar.setFixedWidth(252)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(0)

        brand = QHBoxLayout()
        brand.setContentsMargins(20, 24, 20, 18)
        brand.setSpacing(12)
        brand.addWidget(BrandMark(38))
        names = QVBoxLayout()
        names.setSpacing(0)
        title = make_label("RecoverX", "h2")
        names.addWidget(title)
        names.addWidget(make_label("Read-only data recovery", "caption"))
        brand.addLayout(names, 1)
        side.addLayout(brand)

        self.sidebar = NavRail()
        self.sidebar.add_section("Workspace")
        self.sidebar.add_item("home", "Dashboard")
        self.sidebar.add_section("Recovery")
        self.sidebar.add_item("drive", "Select media")
        self.sidebar.add_item("sliders", "Scan options")
        self.sidebar.add_item("activity", "Scan progress")
        self.sidebar.add_item("folder", "Recovery results")
        self.sidebar.add_item("chart", "Report")
        self.sidebar.add_section("System")
        self.sidebar.add_item("settings", "Settings")
        self.sidebar.currentRowChanged.connect(self._on_sidebar_row_changed)
        side.addWidget(self.sidebar, 1)

        foot = QVBoxLayout()
        foot.setContentsMargins(20, 14, 20, 20)
        foot.setSpacing(6)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.engine_dot = StatusDot("ok", pulse=True, size=14)
        row.addWidget(self.engine_dot)
        self.engine_lbl = make_label("Engine ready", "h3")
        row.addWidget(self.engine_lbl, 1)
        foot.addLayout(row)
        foot.addWidget(
            make_label("Source drives are opened read-only.  v0.1.0", "caption", wrap=True)
        )
        side.addLayout(foot)
        root.addWidget(sidebar)

        # ----- main column
        main = QVBoxLayout()
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        self.demo_banner = Banner("warn", "alert")
        self.demo_banner.setProperty("class", "DemoBanner")
        self.demo_banner.setAccessibleName("Demo Mode Simulation Banner")
        self.demo_banner.set_content(
            "Demo mode is on",
            "You are working with a synthetic test image. Real disks are not accessed.",
            "warn",
            "alert",
        )
        self.demo_banner.setVisible(False)
        banner_wrap = QHBoxLayout()
        banner_wrap.setContentsMargins(36, 16, 36, 0)
        banner_wrap.addWidget(self.demo_banner)
        main.addLayout(banner_wrap)

        self.stack = FadeStack()
        self.stack.setAccessibleName("Main Content Stack")
        self.dashboard_page = DashboardPage(self.session_service)
        self.device_page = DeviceSelectionPage(self.triage_service)
        self.scan_config_page = ScanConfigurationPage()
        self.scan_progress_page = ScanProgressPage()
        self.results_page = RecoveryResultsPage()
        self.report_page = RecoveryReportPage(self.session_service, self.report_service)
        self.settings_page = SettingsPage()
        for page in (
            self.dashboard_page,
            self.device_page,
            self.scan_config_page,
            self.scan_progress_page,
            self.results_page,
            self.report_page,
            self.settings_page,
        ):
            self.stack.addWidget(page)
        main.addWidget(self.stack, 1)
        root.addLayout(main, 1)

        self.toasts = ToastHost(central)
        self.status_bar = self.statusBar()
        if self.status_bar:
            self.status_bar.setSizeGripEnabled(False)
            self.status_bar.hide()
        self.sidebar.setCurrentRow(0)

    def _set_engine(self, text: str, tone: str, pulse: bool = True) -> None:
        self.engine_lbl.setText(text)
        self.engine_dot.set_tone(tone, pulse)

    def _on_sidebar_row_changed(self, row: int) -> None:
        if 0 <= row < self.stack.count():
            self.stack.setCurrentIndex(row)

    def _navigate_to(self, page_index: int) -> None:
        self.sidebar.setCurrentRow(page_index)

    def _connect_signals(self) -> None:
        self.dashboard_page.start_recovery_requested.connect(lambda: self._navigate_to(1))
        self.dashboard_page.resume_session_requested.connect(self._on_resume_session)
        self.dashboard_page.create_image_requested.connect(lambda: self._navigate_to(1))
        self.dashboard_page.view_reports_requested.connect(self._on_open_reports)
        self.device_page.device_selected.connect(self._on_device_selected)
        self.scan_config_page.back_requested.connect(lambda: self._navigate_to(1))
        self.scan_config_page.scan_requested.connect(self._on_start_scan)
        self.scan_progress_page.cancel_requested.connect(self._on_cancel_scan)
        self.results_page.preview_requested.connect(self._on_preview_candidate)
        self.results_page.recovery_requested.connect(self._on_recover_candidates)
        self.results_page.report_requested.connect(self._on_view_report)
        self.report_page.back_to_dashboard.connect(self._on_back_to_dashboard)
        self.settings_page.demo_mode_toggled.connect(self._on_demo_mode_toggled)

    def _on_open_reports(self) -> None:
        if self.current_session:
            self._on_view_report()
        else:
            self._navigate_to(5)

    def _on_device_selected(self, path: str, device: ReadOnlyBlockDevice) -> None:
        self.current_source_path = path
        self.current_device = device
        for i in (2, 3, 4, 5):
            self.sidebar.item(i).set_marker(None)
        self.sidebar.item(1).set_marker("done")

        # Create session in SQLite
        session = self.session_service.create_session(
            source_path=path,
            source_device=device,
            name=f"Recovery_{Path(path).stem}",
        )
        self.current_session = session

        # Update ScanConfigPage
        self.scan_config_page.set_target_info(f"{Path(path).name} ({device.size_bytes:,} bytes)")
        self._navigate_to(2)  # Go to Scan Options

    def _on_resume_session(self, session_id: str) -> None:
        session = self.session_service.get_session(session_id)
        if not session:
            return
        self.current_session = session
        cands = self.session_service.candidate_repo.get_by_session(session_id)
        self.results_page.set_candidates(cands)
        self._navigate_to(4)

    def _on_start_scan(self, enable_carving: bool, scan_lost_volumes: bool) -> None:
        if not self.current_session or not self.current_device:
            QMessageBox.warning(
                self, "No Device", "Please select a storage device or disk image first."
            )
            self._navigate_to(1)
            return

        # Prepare progress page
        self.scan_progress_page.reset()
        self._navigate_to(3)  # Go to progress page

        # Launch worker
        worker = ScanWorker(
            session_service=self.session_service,
            session_id=self.current_session.session_id,
            device=self.current_device,
            enable_carving=enable_carving,
            scan_lost_volumes=scan_lost_volumes,
            parent=self,
        )
        worker.progress_updated.connect(self.scan_progress_page.update_progress)
        worker.scan_completed.connect(self._on_scan_completed)
        worker.scan_failed.connect(self._on_scan_failed)
        worker.scan_cancelled.connect(self._on_scan_cancelled)
        worker.finished.connect(self._on_scan_worker_finished)
        worker.finished.connect(worker.deleteLater)

        self.active_scan_worker = worker
        self._set_engine("Scanning (read-only)", "accent")
        worker.start()

    def _on_scan_worker_finished(self) -> None:
        self.active_scan_worker = None

    def _on_scan_completed(self, result: Any) -> None:
        self._set_engine("Engine ready", "ok")
        self.scan_progress_page.set_running(False)
        self.sidebar.item(2).set_marker("done")
        self.sidebar.item(3).set_marker("done")
        count = len(result.candidates)
        self.toasts.notify(
            f"Scan complete: {count:,} candidate{'s' if count != 1 else ''} found.", "ok", "check"
        )
        self.results_page.set_candidates(result.candidates)
        self.dashboard_page.refresh_sessions()
        self._navigate_to(4)  # Navigate to Results page

    def _on_scan_failed(self, error_msg: str) -> None:
        self._set_engine("Engine ready", "ok")
        self.scan_progress_page.set_running(False)
        QMessageBox.critical(
            self,
            "Scan Error",
            f"The recovery scan encountered an unexpected error:\n{error_msg}",
        )
        self._navigate_to(2)

    def _on_scan_cancelled(self) -> None:
        self._set_engine("Engine ready", "ok")
        self.scan_progress_page.set_running(False)
        self.toasts.notify(
            "Scan stopped safely. Candidates found so far are kept.", "warn", "pause"
        )
        if self.current_session:
            cands = self.session_service.candidate_repo.get_by_session(
                self.current_session.session_id
            )
            self.results_page.set_candidates(cands)
        self._navigate_to(4)

    def _on_cancel_scan(self) -> None:
        if self.active_scan_worker:
            self.scan_progress_page.cancel_btn.setEnabled(False)
            self.active_scan_worker.cancel()

    def _on_preview_candidate(self, candidate: RecoveryCandidate) -> None:
        if not self.current_device:
            QMessageBox.warning(self, "No Device", "No active device loaded for preview.")
            return

        dialog = FilePreviewDialog(candidate, self.current_device, parent=self, async_load=True)
        dialog.exec()

    def _on_recover_candidates(self, candidate_ids: list[str]) -> None:
        if not self.current_session or not self.current_device:
            return

        total_bytes = 0
        cands_map = {c.candidate_id: c for c in self.results_page.all_candidates}
        for cid in candidate_ids:
            if cid in cands_map:
                total_bytes += cands_map[cid].size_bytes

        # Open destination separation dialog
        dialog = RecoveryDestinationDialog(
            source_device=self.current_device,
            resolver=self.resolver,
            total_files=len(candidate_ids),
            total_bytes=total_bytes,
            parent=self,
        )
        if dialog.exec() != RecoveryDestinationDialog.DialogCode.Accepted:
            return

        dest_dir = dialog.selected_destination
        if not dest_dir:
            return

        # Setup Progress Dialog for recovery
        progress_dlg = QProgressDialog(
            "Extracting recovered files to verified destination...",
            "Cancel",
            0,
            len(candidate_ids),
            self,
        )
        progress_dlg.setWindowTitle("Recovering Files")
        progress_dlg.setWindowModality(Qt.WindowModality.WindowModal)
        progress_dlg.setValue(0)
        progress_dlg.show()

        worker = RecoveryWorker(
            session_service=self.session_service,
            session_id=self.current_session.session_id,
            device=self.current_device,
            candidate_ids=candidate_ids,
            destination_dir=dest_dir,
            collision_policy=dialog.selected_policy,
            parent=self,
        )

        def on_recovery_progress(current: int, total: int, fname: str) -> None:
            progress_dlg.setLabelText(f"Extracting ({current}/{total}): {fname}")
            progress_dlg.setValue(current)

        def on_recovery_done(results: list[Any]) -> None:
            progress_dlg.close()
            self.active_recovery_worker = None
            success_count = sum(1 for r in results if r.is_successful)
            self.toasts.notify(
                f"Recovered {success_count} file(s) to {dest_dir}", "ok", "download", ms=6000
            )
            self._on_view_report()

        def on_recovery_error(err: str) -> None:
            progress_dlg.close()
            self.active_recovery_worker = None
            QMessageBox.critical(self, "Recovery Failed", f"File extraction failed:\n{err}")

        worker.progress_updated.connect(on_recovery_progress)
        worker.recovery_completed.connect(on_recovery_done)
        worker.recovery_failed.connect(on_recovery_error)

        self.active_recovery_worker = worker
        worker.start()

    def _on_view_report(self) -> None:
        if self.current_session:
            self.report_page.load_session(self.current_session.session_id)
            self._navigate_to(5)  # Report Page

    def _on_back_to_dashboard(self) -> None:
        self.dashboard_page.refresh_sessions()
        self._navigate_to(0)

    def _on_demo_mode_toggled(self, enabled: bool) -> None:
        self.demo_banner.setVisible(enabled)
        if enabled:
            # Create synthetic demo image in temporary directory
            if self._demo_temp_dir is None:
                self._demo_temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
            demo_img = Path(self._demo_temp_dir.name) / "recoverx_demo_synthetic.raw"
            if not demo_img.exists():
                create_demo_fat16_image(demo_img)
            self.device_page.load_image(str(demo_img))
            self.toasts.notify("Demo mode: synthetic test image loaded.", "warn", "alert")
            self._navigate_to(1)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        """Enforce graceful termination of worker threads upon exit."""
        is_scanning = self.active_scan_worker is not None and self.active_scan_worker.isRunning()
        is_recovering = (
            self.active_recovery_worker is not None and self.active_recovery_worker.isRunning()
        )

        if is_scanning or is_recovering:
            reply = QMessageBox.question(
                self,
                "Exit Confirmation",
                "A recovery operation is currently running in the background.\n"
                "Are you sure you want to cancel and exit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return

            if self.active_scan_worker:
                self.active_scan_worker.cancel()
                self.active_scan_worker.wait(2000)

            if self.active_recovery_worker:
                self.active_recovery_worker.wait(2000)

        if self.device_page.current_reader:
            with contextlib.suppress(Exception):
                self.device_page.current_reader.close()
                self.device_page.current_reader = None

        if self.current_device:
            with contextlib.suppress(Exception):
                self.current_device.close()
                self.current_device = None

        if self._demo_temp_dir:
            with contextlib.suppress(Exception):
                self._demo_temp_dir.cleanup()

        event.accept()
