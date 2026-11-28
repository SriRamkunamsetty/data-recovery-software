"""Render and capture pixel-perfect PNG screenshots of all RecoverX UI pages and dialogs."""

import argparse
import contextlib
import gc
import os
import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QThreadPool
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication

_ROOT_DIR = Path(__file__).resolve().parents[1]
_SRC_DIR = _ROOT_DIR / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))
if str(_ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(_ROOT_DIR))

from recoverx.domain.candidate import RecoveryCandidate  # noqa: E402
from recoverx.domain.enums import (  # noqa: E402
    AllocationState,
    CandidateStatus,
    RecoverySourceMethod,
)
from recoverx.domain.scan import ScanProgress  # noqa: E402
from recoverx.infrastructure.persistence.db import DatabaseManager  # noqa: E402
from recoverx.infrastructure.storage.fixtures import SyntheticImageBuilder  # noqa: E402
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver  # noqa: E402
from recoverx.presentation.design.fonts import configure_fonts  # noqa: E402
from recoverx.presentation.dialogs.preview_dialog import FilePreviewDialog  # noqa: E402
from recoverx.presentation.main_window import MainWindow  # noqa: E402
from recoverx.presentation.theme import apply_theme  # noqa: E402
from recoverx.services.device_triage_service import DeviceTriageService  # noqa: E402
from recoverx.services.report_service import ReportService  # noqa: E402
from recoverx.services.session_service import SessionService  # noqa: E402


def capture_screenshots(output_dir: Path, *, sync_website: bool = False) -> list[Path]:
    """Render each RecoverX page offscreen and save PNG screenshots to output_dir."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("RECOVERX_REDUCE_MOTION", "1")
    output_dir.mkdir(parents=True, exist_ok=True)
    existing_app = QApplication.instance()
    app = existing_app if isinstance(existing_app, QApplication) else QApplication(sys.argv)

    # Preload Windows TrueType fonts so offscreen platform renders real text
    for fp in [
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\segoeuii.ttf",
        r"C:\Windows\Fonts\segoeuiz.ttf",
        r"C:\Windows\Fonts\seguiemj.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
    ]:
        if os.path.exists(fp):
            QFontDatabase.addApplicationFont(fp)

    configure_fonts(app)

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_path = Path(tmp_str)
        db_path = tmp_path / "ui_demo.db"
        db_mgr = DatabaseManager(db_path)
        resolver = FakeVolumeIdentityResolver()
        session_service = SessionService(db_mgr, resolver)
        triage_service = DeviceTriageService()
        report_service = ReportService()

        # Build sample disk image
        builder = SyntheticImageBuilder(total_size_bytes=2 * 1024 * 1024)
        sample_img = tmp_path / "sample_usb.raw"
        builder.build(sample_img)

        apply_theme(app, "dark")
        win = MainWindow(
            session_service=session_service,
            triage_service=triage_service,
            report_service=report_service,
            resolver=resolver,
        )
        try:
            win.resize(1280, 820)
            win.show()
            app.processEvents()

            captured_files: list[Path] = []

            def save_window(name: str) -> Path:
                app.processEvents()
                pix = win.grab()
                dest = output_dir / f"{name}.png"
                pix.save(str(dest), "PNG")
                web_dest = Path("website/assets") / f"{name}.png"
                if sync_website and web_dest.parent.exists():
                    pix.save(str(web_dest), "PNG")
                print(f"Captured {dest.name}")
                captured_files.append(dest)
                return dest

            # 1. Dashboard
            win._navigate_to(0)
            save_window("01_dashboard")

            # 2. Devices page with sample loaded
            win._navigate_to(1)
            win.device_page.load_image(str(sample_img))
            app.processEvents()
            save_window("02_device_selection")

            # 3. Scan Configuration
            win._navigate_to(2)
            save_window("03_scan_configuration")

            # 4. Scan Progress (Simulated active scan)
            win._navigate_to(3)
            win.scan_progress_page.reset()
            win.scan_progress_page.update_progress(
                ScanProgress(
                    phase="carving",
                    bytes_scanned=1024 * 1024 * 42,
                    total_bytes=1024 * 1024 * 64,
                    elapsed_seconds=4.2,
                    candidates_found=18,
                    bad_sectors_found=3,
                    current_sector=86016,
                    estimated_remaining_seconds=2.2,
                )
            )
            save_window("04_scan_progress")

            # 5. Recovery Results with candidates
            win._navigate_to(4)
            cands = [
                RecoveryCandidate(
                    candidate_id="cand-001",
                    source_offset=2048,
                    size_bytes=142850,
                    filename="DCIM_0042.JPG",
                    extension="jpg",
                    status=CandidateStatus.STRUCTURE_VALIDATED,
                    relative_path="Photos/DCIM_0042.JPG",
                    source_method=RecoverySourceMethod.METADATA,
                    allocation_state=AllocationState.DELETED_CHAIN_ASSUMED,
                    sha256_hash="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                    notes="Recovered via exFAT entry set; valid JPEG markers",
                ),
                RecoveryCandidate(
                    candidate_id="cand-002",
                    source_offset=163840,
                    size_bytes=245910,
                    filename="Quarterly_Financials.xlsx",
                    extension="xlsx",
                    status=CandidateStatus.METADATA_RECOVERED,
                    relative_path="Documents/Quarterly_Financials.xlsx",
                    source_method=RecoverySourceMethod.METADATA,
                    allocation_state=AllocationState.DELETED_CHAIN_ASSUMED,
                    sha256_hash="a1b2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0",
                    notes="Recovered via FAT32 LFN; unallocated contiguous chain",
                ),
                RecoveryCandidate(
                    candidate_id="cand-003",
                    source_offset=409600,
                    size_bytes=521040,
                    filename="carved_00006400.pdf",
                    extension="pdf",
                    status=CandidateStatus.SIGNATURE_MATCHED,
                    relative_path="",
                    source_method=RecoverySourceMethod.CARVING,
                    allocation_state=AllocationState.UNALLOCATED,
                    sha256_hash="5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
                    notes="Carved PDF (%PDF-1.4); startxref and %%EOF verified",
                ),
                RecoveryCandidate(
                    candidate_id="cand-004",
                    source_offset=950000,
                    size_bytes=81920,
                    filename="customers.sqlite",
                    extension="sqlite",
                    status=CandidateStatus.STRUCTURE_VALIDATED,
                    relative_path="Databases/customers.sqlite",
                    source_method=RecoverySourceMethod.METADATA,
                    allocation_state=AllocationState.DELETED_CHAIN_ASSUMED,
                    sha256_hash="4b227777d4dd1fc61c6f884f48641d02b4d121d3fd328cb08b5531fcacdabf8a",
                    notes="SQLite 3 database; schema verified",
                ),
                RecoveryCandidate(
                    candidate_id="cand-005",
                    source_offset=1200000,
                    size_bytes=4096,
                    filename="Notes_Corrupt.txt",
                    extension="txt",
                    status=CandidateStatus.UNVERIFIED,
                    relative_path="Notes_Corrupt.txt",
                    source_method=RecoverySourceMethod.METADATA,
                    allocation_state=AllocationState.OVERWRITTEN,
                    status_reason="Clusters reallocated in allocation bitmap",
                    sha256_hash=None,
                    notes="Clusters reallocated in allocation bitmap; marked overwritten",
                ),
            ]
            win.results_page.set_candidates(cands)
            save_window("05_recovery_results")

            # 6. Reports Page
            win._navigate_to(5)
            assert win.device_page.current_reader is not None
            sess = session_service.create_session(
                source_path=str(sample_img),
                source_device=win.device_page.current_reader,
                name="SanDisk Ultra USB 3.0",
                notes="Intact FAT32/exFAT filesystems identified with recoverable deleted files.",
            )
            session_service.candidate_repo.save_batch(sess.session_id, cands)
            win.report_page.load_session(sess.session_id)
            save_window("06_forensic_report")

            # 7. Settings Page (Dark Mode)
            apply_theme(app, "dark")
            win.settings_page._sync_theme("dark")
            win._navigate_to(6)
            save_window("07_application_settings")
            save_window("07_settings_dark")

            # 8. Settings Page (Light Mode)
            apply_theme(app, "light")
            win.settings_page._sync_theme("light")
            win._navigate_to(6)
            save_window("08_settings_light")

            # Restore dark mode
            apply_theme(app, "dark")
            win.settings_page._sync_theme("dark")
            win._navigate_to(6)

            # 9. Preview Dialog
            assert win.device_page.current_reader is not None
            preview_dlg = FilePreviewDialog(
                candidate=cands[0],
                device=win.device_page.current_reader,
                parent=win,
            )
            preview_dlg.resize(750, 600)
            preview_dlg.show()
            app.processEvents()
            pix_dlg = preview_dlg.grab()
            dlg_dest = output_dir / "09_preview_dialog.png"
            pix_dlg.save(str(dlg_dest), "PNG")
            print(f"Captured {dlg_dest.name}")
            captured_files.append(dlg_dest)
            preview_dlg.close()
        finally:
            try:
                if win.device_page.current_reader is not None:
                    win.device_page.current_reader.close()
                    win.device_page.current_reader = None
            except Exception:
                pass
            win.close()
            win.deleteLater()
            with contextlib.suppress(Exception):
                db_mgr.close()
            QThreadPool.globalInstance().waitForDone(5000)
            app.processEvents()
            gc.collect()
            app.processEvents()

    return captured_files


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture RecoverX UI screenshots offscreen.")
    parser.add_argument(
        "out_pos",
        nargs="?",
        default=None,
        help="Optional output directory (positional).",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Output directory for captured PNG screenshots (default: ./artifacts/ui_screenshots).",
    )
    parser.add_argument(
        "--sync-website",
        action="store_true",
        help="Also copy rendered PNGs into website/assets/ if that directory exists.",
    )
    args = parser.parse_args()
    out_dir = Path(args.out or args.out_pos or "artifacts/ui_screenshots")
    capture_screenshots(out_dir, sync_website=args.sync_website)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
