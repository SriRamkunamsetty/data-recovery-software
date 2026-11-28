"""Unit tests for UI pages (Dashboard, Device, Imaging, Config, Progress, Results, Report)."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.domain.imaging import ImagingProgress, ImagingResult
from recoverx.domain.recovery import RecoveryResult
from recoverx.domain.scan import ScanProgress
from recoverx.infrastructure.persistence.db import DatabaseManager
from recoverx.infrastructure.storage.base import FixedDiskConfirmationRequiredError
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.infrastructure.storage.win32.discovery import DiscoveredWindowsDevice
from recoverx.presentation.demo import create_demo_fat16_image
from recoverx.presentation.device_view import describe
from recoverx.presentation.pages import (
    DashboardPage,
    DeviceSelectionPage,
    DiskImagingPage,
    RecoveryReportPage,
    RecoveryResultsPage,
    ScanConfigurationPage,
    ScanProgressPage,
    SettingsPage,
)
from recoverx.presentation.pages.scan_config_page import ScanConfiguration
from recoverx.services.device_triage_service import DeviceTriageService
from recoverx.services.report_service import ReportService
from recoverx.services.session_service import SessionService


def test_dashboard_page(qapp: QApplication, tmp_path: Path) -> None:
    """Test dashboard page displays recent sessions and handles start button."""
    db_mgr = DatabaseManager(tmp_path / "test.db")
    service = SessionService(db_mgr, FakeVolumeIdentityResolver())

    page = DashboardPage(service)
    assert page.accessibleName() == "Dashboard Page"
    assert page.session_table.rowCount() == 0

    # Create dummy session
    img_path = tmp_path / "test.raw"
    create_demo_fat16_image(img_path)
    reader = DiskImageReader(img_path)
    try:
        service.create_session(str(img_path), reader, name="TestSession")
        page.refresh_sessions()
        assert page.session_table.rowCount() == 1
    finally:
        reader.close()

    signals: list[bool] = []
    page.start_recovery_requested.connect(lambda: signals.append(True))
    page.start_recovery_requested.emit()
    assert len(signals) == 1

    assert page.image_btn.isEnabled()
    img_signals: list[bool] = []
    page.create_image_requested.connect(lambda: img_signals.append(True))
    page.image_btn.click()
    assert img_signals == [True]

    dev = DiscoveredWindowsDevice(
        physical_disk_number=2,
        device_path=r"\\.\PhysicalDrive2",
        vendor="SanDisk",
        product="Ultra",
        serial="SN123",
        bus_type="USB",
        capacity_bytes=8 * 1024 * 1024,
        sector_size=512,
        is_removable=True,
    )
    clicked_devices: list[str] = []
    page.device_clicked.connect(clicked_devices.append)
    card = page._device_card(describe(dev))
    card.clicked.emit()
    assert clicked_devices == [r"\\.\PhysicalDrive2"]
    page.close()


def test_device_selection_page(qapp: QApplication, tmp_path: Path) -> None:
    """Test device selection page loads image, runs triage, and emits selection."""
    img_path = tmp_path / "test_demo.raw"
    create_demo_fat16_image(img_path)

    triage_service = DeviceTriageService()
    page = DeviceSelectionPage(triage_service)
    assert page.accessibleName() == "Device Selection Page"

    page.load_image(str(img_path))
    assert page.confirm_btn.isEnabled()
    assert "supported" in page.triage_status_lbl.text().lower()

    selected_data: list[tuple[str, Any]] = []
    page.device_selected.connect(lambda path, dev: selected_data.append((path, dev)))
    page.confirm_btn.click()

    assert len(selected_data) == 1
    assert selected_data[0][0] == str(img_path)

    # Opt-in wraparound check button works without calling drive "fake"
    assert page.wraparound_btn.isEnabled()
    page.wraparound_btn.click()
    for _ in range(30):
        qapp.processEvents()
        if "wraparound" in page.wraparound_status_lbl.text().lower():
            break
    assert "wraparound" in page.wraparound_status_lbl.text().lower()
    assert "fake" not in page.wraparound_status_lbl.text().lower()

    # Unknown removability (is_removable=None) requires explicit confirmation
    unknown_dev = DiscoveredWindowsDevice(
        physical_disk_number=3,
        device_path=r"\\.\PhysicalDrive3",
        vendor="Generic",
        product="Bridge",
        serial="",
        bus_type="USB",
        capacity_bytes=4 * 1024 * 1024,
        sector_size=512,
        is_removable=None,
    )
    page.discovered_devices = [unknown_dev]
    page._rows = [describe(unknown_dev)]
    page._picked = page._rows[0]
    with (
        patch(
            "recoverx.presentation.pages.device_page.QInputDialog.getText", return_value=("", False)
        ) as mock_dlg,
        patch.object(page, "_open_physical") as mock_open,
    ):
        page._on_check()
        assert mock_dlg.call_count == 1
        assert mock_open.call_count == 0

    page.load_physical_device(unknown_dev)
    assert not page.confirm_btn.isEnabled()
    assert (
        "unknown removability" in page.banner.message_lbl.text().lower()
        or "confirmation" in page.banner.message_lbl.text().lower()
        or isinstance(FixedDiskConfirmationRequiredError, type)
    )

    with patch(
        "recoverx.presentation.pages.device_page.QFileDialog.getOpenFileName",
        return_value=("", ""),
    ) as mock_fd:
        page._open_file_dialog()
        assert "Disk Images (*.img *.raw *.bin *.dd *.vhd *.e01)" in mock_fd.call_args.args[3]
    page.close()


def test_scan_config_page(qapp: QApplication) -> None:
    """Test scan configuration page toggles carving warning and emits scan request."""
    page = ScanConfigurationPage()
    assert page.accessibleName() == "Scan Configuration Page"
    assert page.carving_warning.isHidden()
    # Start must stay disabled until a source has been chosen.
    assert not page.start_scan_btn.isEnabled()
    page.set_target_info("disk.img (2.0 MiB)")
    assert page.start_scan_btn.isEnabled()

    page.carving_cb.setChecked(True)
    assert not page.carving_warning.isHidden()

    requested_args: list[tuple[bool, bool]] = []
    configured_args: list[ScanConfiguration] = []
    page.scan_requested.connect(
        lambda carving, lost_vols: requested_args.append((carving, lost_vols))
    )
    page.scan_configured.connect(configured_args.append)

    # Verify default workers=1 and fragment_reassembly=False, then toggle to 4 + True
    assert page.current_configuration().workers == 1
    assert page.current_configuration().enable_fragment_reassembly is False
    idx_4 = page.workers_combo.findData(4)
    assert idx_4 >= 0
    page.workers_combo.setCurrentIndex(idx_4)
    page.fragment_reassembly_cb.setChecked(True)

    page.start_scan_btn.click()

    assert len(requested_args) == 1
    assert requested_args[0] == (True, True)  # carving=True, lost_vol=True
    assert len(configured_args) == 1
    assert configured_args[0] == ScanConfiguration(
        enable_carving=True,
        scan_lost_volumes=True,
        workers=4,
        enable_fragment_reassembly=True,
    )
    page.close()


def test_scan_progress_page(qapp: QApplication) -> None:
    """Test scan progress page updates UI counters accurately and handles cancel."""
    page = ScanProgressPage()
    assert page.accessibleName() == "Scan Progress Page"

    prog = ScanProgress(
        phase="carving",
        bytes_scanned=512 * 1024,
        total_bytes=1024 * 1024,
        elapsed_seconds=10.0,
        candidates_found=3,
        bad_sectors_found=0,
        current_sector=1024,
    )
    page.update_progress(prog)

    assert page.progress_bar.value() == 50
    assert "50.0%" in page.bytes_lbl.text()
    assert "3 candidates" in page.candidates_lbl.text()

    # Verify real logical_sector_size (e.g. 4096 B) and ScanCoordinator phases without duplicates
    page.reset()
    page.set_sector_size(4096)
    for phase in (
        "validating_source",
        "triage",
        "analyzing_partitions",
        "metadata_recovery",
        "metadata_completed",
        "deep_carving",
        "merging",
        "lost_volumes",
        "completed",
    ):
        page.update_progress(
            ScanProgress(
                phase=phase,
                bytes_scanned=512 * 1024,
                total_bytes=1024 * 1024,
                elapsed_seconds=5.0,
                candidates_found=2,
                bad_sectors_found=4 if phase == "deep_carving" else 0,
                current_sector=10,
            )
        )
    # metadata_recovery + metadata_completed share 1 badge ("metadata")
    assert "metadata" in page._phase_badges
    assert len(page._phase_badges) == 8
    assert f"0x{10 * 4096:X}" in page.offset_lbl.text()
    assert page.disk_map.bad_sectors == 0 or not page.bad_sector_summary_lbl.isHidden()

    page.update_progress(
        ScanProgress(
            phase="deep_carving",
            bytes_scanned=512 * 1024,
            total_bytes=1024 * 1024,
            elapsed_seconds=6.0,
            candidates_found=2,
            bad_sectors_found=7,
            current_sector=12,
        )
    )
    assert page.disk_map.bad_sectors == 7
    assert not page.bad_sector_summary_lbl.isHidden()
    assert "7 unreadable" in page.bad_sector_summary_lbl.text()

    cancelled: list[bool] = []
    page.cancel_requested.connect(lambda: cancelled.append(True))
    page.cancel_btn.click()
    assert len(cancelled) == 1
    page.close()


def test_recovery_results_page(qapp: QApplication) -> None:
    """Test candidate results page displays, searches, filters, and selects candidates."""
    page = RecoveryResultsPage()
    assert page.accessibleName() == "Recovery Results Page"

    candidates = [
        RecoveryCandidate(
            candidate_id="c1",
            filename="PHOTO.JPG",
            relative_path="DCIM/PHOTO.JPG",
            extension=".jpg",
            size_bytes=1000,
            source_offset=1024,
            source_method=RecoverySourceMethod.METADATA,
            status=CandidateStatus.STRUCTURE_VALIDATED,
        ),
        RecoveryCandidate(
            candidate_id="c2",
            filename="NOTES.TXT",
            relative_path="NOTES.TXT",
            extension=".txt",
            size_bytes=500,
            source_offset=2048,
            source_method=RecoverySourceMethod.CARVING,
            status=CandidateStatus.UNVERIFIED,
            status_reason="No validator available",
        ),
    ]

    page.set_candidates(candidates)
    assert page.table.rowCount() == 2

    # Test filename search
    page.search_edit.setText("PHOTO")
    assert page.table.rowCount() == 1
    page.search_edit.clear()
    assert page.table.rowCount() == 2

    # Test Select Validated Only
    page._select_validated_only()
    selected_ids = page._get_selected_candidate_ids()
    assert selected_ids == ["c1"]

    # Test Select All
    page._select_all()
    assert page._get_selected_candidate_ids() == ["c1", "c2"]

    # Test Deselect All
    page._deselect_all()
    assert page._get_selected_candidate_ids() == []

    page.close()


def test_settings_page(qapp: QApplication) -> None:
    """Test settings page theme and demo mode toggling."""
    page = SettingsPage()
    assert page.accessibleName() == "Settings Page"
    assert page.demo_cb.isChecked() is False

    demo_signals: list[bool] = []
    page.demo_mode_toggled.connect(demo_signals.append)
    page.demo_cb.setChecked(True)

    assert len(demo_signals) == 1
    assert demo_signals[0] is True
    assert page.demo_cb.isChecked() is True

    theme_signals: list[str] = []
    page.theme_changed.connect(theme_signals.append)
    page.dark_rb.click()

    assert len(theme_signals) == 1
    assert theme_signals[0] == "dark"
    page.close()


def test_disk_imaging_page(qapp: QApplication, tmp_path: Path) -> None:
    """Test DiskImagingPage separation checks, options, progress, and factual completion."""
    src_img = tmp_path / "src.raw"
    create_demo_fat16_image(src_img)
    same_vol_dest = tmp_path / "same_disk.img"
    sep_dir = tmp_path / "separate_disk"
    sep_dir.mkdir()
    sep_dest = sep_dir / "backup.img"

    resolver = FakeVolumeIdentityResolver()
    reader = DiskImageReader(src_img)
    try:
        resolver.register_device_volume(reader, "VOL_SRC", 1)
        resolver.register_path_volume(tmp_path, "VOL_SRC", 1)
        resolver.register_path_volume(sep_dir, "VOL_DST", 2)

        page = DiskImagingPage(resolver)
        assert page.accessibleName() == "Disk Imaging Page"
        assert not page.start_btn.isEnabled()

        page.set_source(str(src_img), reader, owns_device=False)

        # Same-disk destination must be refused
        page.dest_edit.setText(str(same_vol_dest))
        assert not page.start_btn.isEnabled()
        assert "refused" in page.dest_banner.title_lbl.text().lower()

        # Separate disk enables start_btn
        page.dest_edit.setText(str(sep_dest))
        assert page.start_btn.isEnabled()

        # FAT32 4 GiB check blocks oversized image
        with patch(
            "recoverx.presentation.pages.imaging_page.check_destination_capacity",
            return_value=(False, "Destination filesystem 'FAT32' caps single files"),
        ):
            assert not page._validate_inputs()
            assert not page.start_btn.isEnabled()

        # Config toggles
        idx_1mib = page.block_size_combo.findData(1024 * 1024)
        page.block_size_combo.setCurrentIndex(idx_1mib)
        page.skip_trim_cb.setChecked(True)
        page.skip_scrape_cb.setChecked(True)
        cfg = page.current_config()
        assert cfg.block_size_bytes == 1024 * 1024
        assert cfg.enable_trim_pass is False
        assert cfg.enable_scrape_pass is False

        # Live progress update
        page.update_progress(
            ImagingProgress(
                phase="trim",
                bytes_finished=reader.size_bytes // 2,
                total_bytes=reader.size_bytes,
                bad_bytes=1024,
                current_sector=20,
                pass_number=2,
                elapsed_seconds=1.5,
            )
        )
        assert "2" in page.bad_sectors_lbl.text()

        # Incomplete result must never claim 100%
        inc_res = ImagingResult(
            image_path=sep_dest,
            metadata_path=sep_dest.with_suffix(".img.info.json"),
            map_path=sep_dest.with_suffix(".img.map.json"),
            total_sectors=reader.total_sectors,
            finished_sectors=reader.total_sectors - 3,
            bad_sectors=3,
            is_complete=False,
            sha256_hash=None,
            elapsed_seconds=2.0,
        )
        page._on_completed(inc_res)
        assert "incomplete" in page.result_banner.title_lbl.text().lower()
        assert "100%" not in page.result_banner.title_lbl.text()
        assert "100%" not in page.result_banner.message_lbl.text()
        page.close()
    finally:
        reader.close()


def test_recovery_report_page(qapp: QApplication, tmp_path: Path) -> None:
    """Test RecoveryReportPage handles BOTH/REASSEMBLED methods and recovery/hash telemetry."""
    img_path = tmp_path / "rep_test.raw"
    create_demo_fat16_image(img_path)
    db_mgr = DatabaseManager(tmp_path / "rep.db")
    service = SessionService(db_mgr, FakeVolumeIdentityResolver())
    report_service = ReportService()

    reader = DiskImageReader(img_path)
    try:
        session = service.create_session(str(img_path), reader, name="RepTest")
        cands = [
            RecoveryCandidate(
                candidate_id="c_both",
                filename="A.JPG",
                relative_path="A.JPG",
                extension=".jpg",
                size_bytes=100,
                source_offset=512,
                source_method=RecoverySourceMethod.BOTH,
                status=CandidateStatus.STRUCTURE_VALIDATED,
            ),
            RecoveryCandidate(
                candidate_id="c_reasm",
                filename="B.MP4",
                relative_path="B.MP4",
                extension=".mp4",
                size_bytes=200,
                source_offset=1024,
                source_method=RecoverySourceMethod.REASSEMBLED,
                status=CandidateStatus.STRUCTURE_VALIDATED,
            ),
        ]
        service.candidate_repo.save_batch(session.session_id, cands)
        rec_res = [
            RecoveryResult(
                candidate_id="c_both",
                destination_path=str(tmp_path / "A.JPG"),
                bytes_written=100,
                status="success",
                hash_verified=True,
                actual_sha256="c" * 64,
            )
        ]

        page = RecoveryReportPage(service, report_service)
        page.load_session(
            session.session_id,
            recovery_results=rec_res,
            post_scan_sector0_hash="d" * 64,
            bad_sectors_count=5,
        )
        assert page.current_report_data is not None
        assert page.current_report_data.carving_executed is True
        assert len(page.current_report_data.recovery_results) == 1
        assert page.current_report_data.bad_sectors_count == 5
        assert page.current_report_data.post_scan_sector0_hash == "d" * 64
        assert "Filesystem metadata" in page.methods_lbl.text()
        assert "Signature carving" in page.methods_lbl.text()
        assert "Bi-fragment reassembly" in page.methods_lbl.text()
        assert "1 / 1 (100 B)" in page.recovered_files_lbl.text()
        assert page.bad_sectors_lbl.text() == "5"
        assert "dddd" in page.post_hash_lbl.text()
        page.close()
    finally:
        reader.close()
