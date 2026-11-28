"""Unit tests for ScanCoordinator orchestration, carving offer check, and candidate merging."""

from pathlib import Path
from unittest.mock import patch

import pytest

from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import (
    CandidateStatus,
    DeviceTriageStatus,
    FileSystemType,
    RecoverySourceMethod,
)
from recoverx.domain.session import CancellationToken, ScanCancelledError
from recoverx.infrastructure.persistence.db import DatabaseManager
from recoverx.infrastructure.storage.fault import ByteRange, FaultConfig, FaultInjectionReader
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from recoverx.infrastructure.storage.resolver import (
    DestinationOnSourceError,
    FakeVolumeIdentityResolver,
)
from recoverx.services.scan_coordinator import ScanCoordinator
from recoverx.services.session_service import SessionService
from tests.fixtures.fat_builder import SyntheticFatBuilder


def test_deep_scan_never_starts_without_explicit_request(tmp_path: Path) -> None:
    """Acceptance check: deep scan (carving) NEVER starts without an explicit request."""
    img_path = tmp_path / "fat_test.img"
    builder = SyntheticFatBuilder(fs_type=FileSystemType.FAT32, volume_label="TEST_FAT")
    builder.build(img_path)

    with DiskImageReader(img_path) as reader:
        coordinator = ScanCoordinator()

        # Call without enable_carving (default is False)
        result = coordinator.coordinate_scan(reader, enable_carving=False)

        assert result.carving_executed is False
        # All found candidates must have come from metadata, not carving
        for cand in result.candidates:
            assert cand.source_method == RecoverySourceMethod.METADATA


def test_carving_runs_when_explicitly_requested(tmp_path: Path) -> None:
    """Test that carving runs when enable_carving=True and candidates are merged."""
    img_path = tmp_path / "fat_with_deleted.img"
    builder = SyntheticFatBuilder(fs_type=FileSystemType.FAT32, volume_label="TEST_FAT")
    # Add a deleted JPEG file
    builder.add_file(
        filename="PHOTO.JPG",
        content=(
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xdb\x00C\x00"
            + b"\x01" * 64
            + b"\xff\xc0\x00\x0b\x08\x00\x08\x00\x08\x01\x01\x11\x00"
            + b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xbf"
            + b"\xff\xd9"
        ),
        is_deleted=True,
    )
    builder.build(img_path)

    with DiskImageReader(img_path) as reader:
        coordinator = ScanCoordinator()
        result = coordinator.coordinate_scan(reader, enable_carving=True)

        assert result.carving_executed is True
        assert len(result.candidates) >= 1

        # The deleted photo should be found and merged
        found = next((c for c in result.candidates if "PHOTO" in c.filename), None)
        assert found is not None
        # Merged candidate preserves metadata name and path
        assert found.filename == "PHOTO.JPG"
        assert found.source_method == RecoverySourceMethod.BOTH


def test_merge_and_deduplicate_status_upgrade() -> None:
    """Test candidate merging upgrades status to STRUCTURE_VALIDATED while preserving metadata."""
    coordinator = ScanCoordinator()

    meta_cand = RecoveryCandidate(
        candidate_id="meta_1",
        filename="FAMILY.JPG",
        relative_path="DCIM/100CANON/FAMILY.JPG",
        extension=".jpg",
        size_bytes=5000,
        source_offset=1048576,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
        created_at=1600000000.0,
        modified_at=1600000100.0,
    )

    carved_cand = RecoveryCandidate(
        candidate_id="carved_1",
        filename="carved_001048576.jpg",
        relative_path="",
        extension=".jpg",
        size_bytes=5000,
        source_offset=1048576,  # Same offset
        source_method=RecoverySourceMethod.CARVING,
        status=CandidateStatus.STRUCTURE_VALIDATED,  # Carving verified payload
        sha256_hash="c" * 64,
    )

    merged = coordinator._merge_and_deduplicate([meta_cand], [carved_cand])
    assert len(merged) == 1

    result = merged[0]
    # Retains rich metadata attributes
    assert result.filename == "FAMILY.JPG"
    assert result.relative_path == "DCIM/100CANON/FAMILY.JPG"
    assert result.created_at == 1600000000.0
    assert result.modified_at == 1600000100.0
    # Status upgraded to Structure validated and method marked Both
    assert result.status == CandidateStatus.STRUCTURE_VALIDATED
    assert result.source_method == RecoverySourceMethod.BOTH
    assert result.sha256_hash == "c" * 64
    assert "Carving validated" in result.notes


def test_scan_coordinator_cancellation(tmp_path: Path) -> None:
    """Test that cancellation token immediately halts coordination."""
    img_path = tmp_path / "cancel.img"
    img_path.write_bytes(b"\x00" * 32768)

    with DiskImageReader(img_path) as reader:
        coordinator = ScanCoordinator()
        token = CancellationToken()
        token.cancel()  # Pre-cancel

        with pytest.raises(ScanCancelledError, match="cancelled by user"):
            coordinator.coordinate_scan(reader, cancellation_token=token)


def test_triage_can_scan_false_halts_scan_with_warning() -> None:
    """When triage_result.can_scan is False (BitLocker or 0-byte), scan halts cleanly."""
    coordinator = ScanCoordinator()

    # 1. BitLocker encrypted volume
    fve_buf = bytearray(32768)
    fve_buf[3:11] = b"-FVE-FS-"
    fve_dev = MemoryBlockDevice(bytes(fve_buf))
    res_fve = coordinator.coordinate_scan(fve_dev, enable_carving=True)
    assert res_fve.triage_result.status == DeviceTriageStatus.ENCRYPTED_VOLUME
    assert res_fve.triage_result.can_scan is False
    assert res_fve.candidates == []
    assert res_fve.partitions == []
    assert res_fve.carving_executed is False
    assert len(res_fve.warnings) >= 1

    # 2. Controller failure (0-byte capacity)
    zero_dev = MemoryBlockDevice(b"")
    res_zero = coordinator.coordinate_scan(zero_dev, enable_carving=True)
    assert res_zero.triage_result.status == DeviceTriageStatus.CONTROLLER_FAILURE
    assert res_zero.triage_result.can_scan is False
    assert res_zero.candidates == []
    assert res_zero.carving_executed is False
    assert len(res_zero.warnings) >= 1

    # 3. allow_encrypted_carving=True permits scanning BitLocker volume
    res_override = coordinator.coordinate_scan(
        fve_dev, enable_carving=True, allow_encrypted_carving=True
    )
    assert res_override.carving_executed is True


def test_carving_progress_forwards_real_bad_sectors_and_scanner_opts(tmp_path: Path) -> None:
    """Carving progress forwards real bad_sectors_found and scanner kwargs."""
    img_path = tmp_path / "faulty_carve.img"
    img_path.write_bytes(b"\x00" * (128 * 1024))

    fault_cfg = FaultConfig(unreadable_ranges=[ByteRange(64 * 1024, 66 * 1024)])
    seen_bad: list[int] = []

    with DiskImageReader(img_path) as base_reader:
        faulty = FaultInjectionReader(base_reader, config=fault_cfg)
        coordinator = ScanCoordinator()

        with patch("recoverx.services.scan_coordinator.CarvingScanner") as scanner_cls:
            scanner_inst = scanner_cls.return_value

            def fake_scan(dev: object, token: object = None) -> list[RecoveryCandidate]:
                cb = scanner_cls.call_args.kwargs["progress_callback"]
                from recoverx.domain.scan import ScanProgress

                cb(
                    ScanProgress(
                        phase="carving",
                        bytes_scanned=65536,
                        total_bytes=faulty.size_bytes,
                        elapsed_seconds=0.1,
                        candidates_found=0,
                        bad_sectors_found=4,
                        current_sector=128,
                    )
                )
                return []

            scanner_inst.scan.side_effect = fake_scan

            coordinator.coordinate_scan(
                faulty,
                enable_carving=True,
                workers=3,
                readahead_chunks=8,
                enable_fragment_reassembly=True,
                progress_callback=lambda p: seen_bad.append(p.bad_sectors_found),
            )

            kwargs = scanner_cls.call_args.kwargs
            assert kwargs["workers"] == 3
            assert kwargs["readahead_chunks"] == 8
            assert kwargs["enable_fragment_reassembly"] is True

    assert 4 in seen_bad


def test_merge_and_deduplicate_preserves_distinct_entries_at_same_offset() -> None:
    """Two distinct metadata entries sharing source_offset (e.g. 0-byte files) are not dropped."""
    coordinator = ScanCoordinator()
    zero_a = RecoveryCandidate(
        candidate_id="m_a",
        filename="EMPTY_A.TXT",
        relative_path="EMPTY_A.TXT",
        extension="txt",
        size_bytes=0,
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
    )
    zero_b = RecoveryCandidate(
        candidate_id="m_b",
        filename="EMPTY_B.TXT",
        relative_path="EMPTY_B.TXT",
        extension="txt",
        size_bytes=0,
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
    )

    merged = coordinator._merge_and_deduplicate([zero_a, zero_b], [])
    assert len(merged) == 2
    assert {c.filename for c in merged} == {"EMPTY_A.TXT", "EMPTY_B.TXT"}


def test_session_service_enforces_work_dir_and_forwards_scan_opts(tmp_path: Path) -> None:
    """SessionService checks work_directory separation on images and forwards worker options."""
    db = DatabaseManager(tmp_path / "db" / "test.db")
    resolver = FakeVolumeIdentityResolver()
    dev = MemoryBlockDevice(b"\x00" * 4096)

    # Register default work_dir on same volume as source device without passing explicit work_dir
    svc = SessionService(db_manager=db, resolver=resolver)
    resolver.register_device_volume(dev, "SAME_VOL", physical_disk_number=1)
    resolver.register_path_volume(svc.work_directory, "SAME_VOL", physical_disk_number=1)

    with pytest.raises(DestinationOnSourceError):
        svc.create_session("img.raw", dev)

    # With separate work_dir, session creation succeeds and run_scan forwards workers/fragments
    work_dir = tmp_path / "safe_work"
    work_dir.mkdir()
    resolver.register_path_volume(work_dir, "SAFE_VOL", physical_disk_number=2)
    svc_ok = SessionService(db_manager=db, resolver=resolver, work_directory=work_dir)
    sess = svc_ok.create_session("img.raw", dev)

    with patch.object(
        svc_ok.coordinator,
        "coordinate_scan",
        wraps=svc_ok.coordinator.coordinate_scan,
    ) as coord_spy:
        svc_ok.run_scan(
            sess.session_id,
            dev,
            enable_carving=False,
            workers=2,
            enable_fragment_reassembly=True,
        )
        assert coord_spy.call_args.kwargs["workers"] == 2
        assert coord_spy.call_args.kwargs["enable_fragment_reassembly"] is True

    db.close()
