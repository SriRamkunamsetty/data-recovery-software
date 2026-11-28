"""Unit tests for background ScanWorker, ImagingWorker, and RecoveryWorker threads."""

from pathlib import Path
from typing import Any
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from recoverx.config import CollisionPolicy
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.domain.imaging import ImagingConfig, ImagingProgress, ImagingResult
from recoverx.domain.recovery import RecoveryResult
from recoverx.infrastructure.persistence.db import DatabaseManager
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.presentation.demo import create_demo_fat16_image
from recoverx.presentation.workers import ImagingWorker, RecoveryWorker, ScanWorker
from recoverx.services.disk_imaging_service import DiskImagingService, ImagingError
from recoverx.services.session_service import SessionService


def test_scan_worker_execution(qapp: QApplication, tmp_path: Path) -> None:
    """Test ScanWorker emits progress and completed signals with discovered candidates."""
    img_path = tmp_path / "test_demo.raw"
    create_demo_fat16_image(img_path)

    db_path = tmp_path / "test.db"
    db_mgr = DatabaseManager(db_path)
    resolver = FakeVolumeIdentityResolver()
    service = SessionService(db_manager=db_mgr, resolver=resolver)

    reader = DiskImageReader(img_path)
    try:
        session = service.create_session(str(img_path), reader)

        worker = ScanWorker(
            session_service=service,
            session_id=session.session_id,
            device=reader,
            enable_carving=True,
            scan_lost_volumes=True,
        )

        progresses: list[Any] = []
        completed_results: list[Any] = []
        failed_errors: list[str] = []

        worker.progress_updated.connect(progresses.append)
        worker.scan_completed.connect(completed_results.append)
        worker.scan_failed.connect(failed_errors.append)

        # Run synchronously on the current thread for deterministic testing
        worker.run()

        assert len(failed_errors) == 0
        assert len(completed_results) == 1
        result = completed_results[0]
        assert len(result.candidates) >= 1
        assert len(progresses) >= 1
    finally:
        reader.close()


def test_scan_worker_cancellation(qapp: QApplication, tmp_path: Path) -> None:
    """Test ScanWorker responds to cancellation token and emits scan_cancelled."""
    img_path = tmp_path / "test_demo.raw"
    create_demo_fat16_image(img_path)

    db_path = tmp_path / "test.db"
    db_mgr = DatabaseManager(db_path)
    resolver = FakeVolumeIdentityResolver()
    service = SessionService(db_manager=db_mgr, resolver=resolver)

    reader = DiskImageReader(img_path)
    try:
        session = service.create_session(str(img_path), reader)

        worker = ScanWorker(
            session_service=service,
            session_id=session.session_id,
            device=reader,
            enable_carving=False,
            scan_lost_volumes=False,
        )

        cancelled_events: list[bool] = []
        worker.scan_cancelled.connect(lambda: cancelled_events.append(True))

        # Cancel immediately before execution
        worker.cancel()
        worker.run()

        assert len(cancelled_events) == 1
    finally:
        reader.close()


def test_recovery_worker_execution(qapp: QApplication, tmp_path: Path) -> None:
    """Test RecoveryWorker extracts candidates safely to destination directory."""
    img_path = tmp_path / "test_demo.raw"
    create_demo_fat16_image(img_path)

    dest_dir = tmp_path / "recovered_out"
    dest_dir.mkdir()

    db_path = tmp_path / "test.db"
    db_mgr = DatabaseManager(db_path)
    resolver = FakeVolumeIdentityResolver()
    service = SessionService(db_manager=db_mgr, resolver=resolver)

    reader = DiskImageReader(img_path)
    try:
        session = service.create_session(str(img_path), reader)

        # Seed candidate in candidate repo
        candidate = RecoveryCandidate(
            candidate_id="cand_test_01",
            filename="README.TXT",
            relative_path="README.TXT",
            extension=".txt",
            size_bytes=50,
            source_offset=0x200,
            source_method=RecoverySourceMethod.METADATA,
            status=CandidateStatus.METADATA_RECOVERED,
        )
        service.candidate_repo.save_batch(session.session_id, [candidate])

        worker = RecoveryWorker(
            session_service=service,
            session_id=session.session_id,
            device=reader,
            candidate_ids=[candidate.candidate_id],
            destination_dir=dest_dir,
            collision_policy=CollisionPolicy.RENAME,
        )

        progress_calls: list[tuple[int, int, str]] = []
        completed_results: list[Any] = []
        failed_errors: list[str] = []

        worker.progress_updated.connect(lambda c, t, f: progress_calls.append((c, t, f)))
        worker.recovery_completed.connect(completed_results.append)
        worker.recovery_failed.connect(failed_errors.append)

        worker.run()

        assert len(failed_errors) == 0
        assert len(completed_results) == 1
        assert len(progress_calls) == 1
        assert len(worker.results) == 1
        assert isinstance(completed_results[0][0], RecoveryResult)
    finally:
        reader.close()


def test_scan_worker_forwards_workers_and_fragment_reassembly(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Test ScanWorker forwards workers & enable_fragment_reassembly to SessionService.run_scan."""
    img_path = tmp_path / "test_demo.raw"
    create_demo_fat16_image(img_path)

    db_mgr = DatabaseManager(tmp_path / "test.db")
    resolver = FakeVolumeIdentityResolver()
    service = SessionService(db_manager=db_mgr, resolver=resolver)

    reader = DiskImageReader(img_path)
    try:
        session = service.create_session(str(img_path), reader)
        worker = ScanWorker(
            session_service=service,
            session_id=session.session_id,
            device=reader,
            enable_carving=True,
            scan_lost_volumes=True,
            workers=4,
            enable_fragment_reassembly=True,
        )
        with patch.object(service, "run_scan", wraps=service.run_scan) as spy_run_scan:
            worker.run()
            assert spy_run_scan.call_count == 1
            kwargs = spy_run_scan.call_args.kwargs
            assert kwargs["workers"] == 4
            assert kwargs["enable_fragment_reassembly"] is True
    finally:
        reader.close()


def test_imaging_worker_execution(qapp: QApplication, tmp_path: Path) -> None:
    """Test ImagingWorker acquires an image and emits progress and ImagingResult."""
    src_img = tmp_path / "source.raw"
    create_demo_fat16_image(src_img)
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    dest_img = dest_dir / "acquired.img"

    resolver = FakeVolumeIdentityResolver()
    reader = DiskImageReader(src_img)
    try:
        resolver.register_device_volume(reader, "SRC_VOL", 1)
        resolver.register_path_volume(dest_dir, "DEST_VOL", 2)
        imaging_service = DiskImagingService(resolver)
        worker = ImagingWorker(
            imaging_service=imaging_service,
            source_device=reader,
            destination_image_path=dest_img,
            config=ImagingConfig(block_size_bytes=64 * 1024),
            resume=False,
        )
        progresses: list[ImagingProgress] = []
        completed: list[ImagingResult] = []
        failed: list[str] = []
        worker.progress_updated.connect(progresses.append)
        worker.completed.connect(completed.append)
        worker.failed.connect(failed.append)

        worker.run()

        assert failed == []
        assert len(completed) == 1
        result = completed[0]
        assert result.is_complete is True
        assert result.bad_sectors == 0
        assert dest_img.exists()
        assert dest_img.with_suffix(".img.map").exists()
        assert dest_img.with_suffix(".img.badsectors.json").exists()
        assert len(progresses) >= 1
    finally:
        reader.close()


def test_imaging_worker_cancellation_and_failure(qapp: QApplication, tmp_path: Path) -> None:
    """Test ImagingWorker emits cancelled on cancel() and failed on ImagingError."""
    src_img = tmp_path / "source.raw"
    create_demo_fat16_image(src_img)
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    dest_img = dest_dir / "acquired.img"

    resolver = FakeVolumeIdentityResolver()
    reader = DiskImageReader(src_img)
    try:
        resolver.register_device_volume(reader, "SRC_VOL", 1)
        resolver.register_path_volume(dest_dir, "DEST_VOL", 2)
        imaging_service = DiskImagingService(resolver)

        worker = ImagingWorker(
            imaging_service=imaging_service,
            source_device=reader,
            destination_image_path=dest_img,
        )
        cancelled: list[bool] = []
        failed: list[str] = []
        worker.cancelled.connect(lambda: cancelled.append(True))
        worker.failed.connect(failed.append)
        worker.cancel()
        worker.run()

        assert cancelled == [True]
        assert failed == []

        worker_err = ImagingWorker(
            imaging_service=imaging_service,
            source_device=reader,
            destination_image_path=dest_img,
        )
        failed_err: list[str] = []
        worker_err.failed.connect(failed_err.append)
        with patch.object(imaging_service, "acquire_image", side_effect=ImagingError("disk full")):
            worker_err.run()
        assert failed_err == ["disk full"]
    finally:
        reader.close()
