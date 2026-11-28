"""Background execution worker threads for non-blocking UI scans, imaging, and recoveries."""

import logging
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QThread, Signal

from recoverx.config import CollisionPolicy
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.imaging import ImagingConfig, ImagingProgress
from recoverx.domain.recovery import RecoveryResult
from recoverx.domain.scan import ScanProgress
from recoverx.domain.session import CancellationToken, ScanCancelledError
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice
from recoverx.services.disk_imaging_service import DiskImagingService, ImagingCancelledError
from recoverx.services.session_service import SessionService

logger = logging.getLogger(__name__)


class ScanWorker(QThread):
    """Background worker thread executing coordinated device scans without blocking the UI.

    Section 14 of MASTER_PROMPT.md:
    Scans, imaging, and recovery run in workers (QThread with signals and slots only;
    never touch widgets from workers).
    """

    progress_updated = Signal(object)  # ScanProgress
    scan_completed = Signal(object)  # ScanCoordinatorResult
    scan_failed = Signal(str)  # error message
    scan_cancelled = Signal()

    def __init__(
        self,
        session_service: SessionService,
        session_id: str,
        device: ReadOnlyBlockDevice,
        enable_carving: bool = False,
        scan_lost_volumes: bool = True,
        workers: int = 1,
        enable_fragment_reassembly: bool = False,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self.session_service = session_service
        self.session_id = session_id
        self.device = device
        self.enable_carving = enable_carving
        self.scan_lost_volumes = scan_lost_volumes
        self.workers = max(1, int(workers))
        self.enable_fragment_reassembly = enable_fragment_reassembly
        self._cancellation_token = CancellationToken()

    def cancel(self) -> None:
        """Signal cooperative cancellation to this scan worker."""
        logger.info("Signaling cancellation to ScanWorker for session %s", self.session_id)
        self._cancellation_token.cancel()

    def run(self) -> None:
        """Worker main loop running on the dedicated background thread."""
        try:

            def progress_callback(progress: ScanProgress) -> None:
                self.progress_updated.emit(progress)

            result = self.session_service.run_scan(
                session_id=self.session_id,
                device=self.device,
                enable_carving=self.enable_carving,
                scan_lost_volumes=self.scan_lost_volumes,
                progress_callback=progress_callback,
                cancellation_token=self._cancellation_token,
                workers=self.workers,
                enable_fragment_reassembly=self.enable_fragment_reassembly,
            )

            self.scan_completed.emit(result)

        except ScanCancelledError:
            logger.info("ScanWorker cancelled cleanly for session %s", self.session_id)
            self.scan_cancelled.emit()
        except Exception as exc:
            logger.exception("ScanWorker failed with error: %s", exc)
            self.scan_failed.emit(str(exc))


class ImagingWorker(QThread):
    """Background worker thread executing multi-pass forensic disk imaging."""

    progress_updated = Signal(object)  # ImagingProgress
    completed = Signal(object)  # ImagingResult
    failed = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        imaging_service: DiskImagingService,
        source_device: ReadOnlyBlockDevice,
        destination_image_path: Path | str,
        config: ImagingConfig | None = None,
        resume: bool = False,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self.imaging_service = imaging_service
        self.source_device = source_device
        self.destination_image_path = Path(destination_image_path)
        self.config = config
        self.resume = resume
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Request cooperative cancellation of the imaging job."""
        logger.info("Signaling cancellation to ImagingWorker for %s", self.destination_image_path)
        self._cancel_event.set()

    def run(self) -> None:
        """Execute multi-pass disk acquisition on the worker thread."""
        try:

            def progress_callback(progress: ImagingProgress) -> None:
                self.progress_updated.emit(progress)

            result = self.imaging_service.acquire_image(
                source_device=self.source_device,
                destination_image_path=self.destination_image_path,
                config=self.config,
                resume=self.resume,
                progress_callback=progress_callback,
                should_cancel=self._cancel_event.is_set,
            )
            self.completed.emit(result)
        except ImagingCancelledError:
            logger.info("ImagingWorker cancelled cleanly for %s", self.destination_image_path)
            self.cancelled.emit()
        except Exception as exc:
            logger.exception("ImagingWorker failed with error: %s", exc)
            self.failed.emit(str(exc))


class RecoveryWorker(QThread):
    """Background worker thread executing safe file recovery without blocking the UI."""

    progress_updated = Signal(int, int, str)  # current, total, filename
    recovery_completed = Signal(list)  # list[RecoveryResult]
    recovery_failed = Signal(str)  # error message

    def __init__(
        self,
        session_service: SessionService,
        session_id: str,
        device: ReadOnlyBlockDevice,
        candidate_ids: list[str],
        destination_dir: Path | str,
        collision_policy: CollisionPolicy = CollisionPolicy.RENAME,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self.session_service = session_service
        self.session_id = session_id
        self.device = device
        self.candidate_ids = candidate_ids
        self.destination_dir = destination_dir
        self.collision_policy = collision_policy
        self.results: list[RecoveryResult] = []

    def run(self) -> None:
        """Extract candidates in background thread."""
        try:

            def progress_callback(
                current: int,
                total: int,
                cand: RecoveryCandidate,
                res: RecoveryResult,
            ) -> None:
                self.progress_updated.emit(current, total, cand.filename)

            results = self.session_service.recover_candidates(
                session_id=self.session_id,
                device=self.device,
                candidate_ids=self.candidate_ids,
                destination_dir=self.destination_dir,
                collision_policy=self.collision_policy,
                progress_callback=progress_callback,
            )
            self.results = list(results)
            self.recovery_completed.emit(self.results)
        except Exception as exc:
            logger.exception("RecoveryWorker failed with error: %s", exc)
            self.recovery_failed.emit(str(exc))
