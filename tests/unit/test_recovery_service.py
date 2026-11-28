"""Unit and integration tests for RecoveryService."""

from pathlib import Path
from unittest.mock import patch

import pytest

from recoverx.carving.scanner import CarvingScanner
from recoverx.config import CollisionPolicy
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.infrastructure.storage.fixtures import (
    ImageHashSnapshot,
    SyntheticImageBuilder,
)
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from recoverx.infrastructure.storage.resolver import (
    DestinationOnSourceError,
    FakeVolumeIdentityResolver,
)
from recoverx.services.candidate_reader import read_candidate_preview_bytes, read_resident_bytes
from recoverx.services.recovery_service import RecoveryService
from tests.fixtures.sample_files import create_minimal_jpeg, create_minimal_png


@pytest.fixture
def recovery_test_env(
    tmp_path: Path,
) -> tuple[Path, Path, FakeVolumeIdentityResolver]:
    """Create a synthetic disk image, destination directory, and configured resolver."""
    jpeg_data = create_minimal_jpeg()
    png_data = create_minimal_png()

    builder = SyntheticImageBuilder(total_size_bytes=128 * 1024)
    builder.add_file("photo.jpg", jpeg_data, offset=2048)
    builder.add_file("chart.png", png_data, offset=32768)

    img_path = tmp_path / "source_device.img"
    manifest = builder.build(img_path)

    dest_dir = tmp_path / "safe_recovery_dest"
    dest_dir.mkdir()

    resolver = FakeVolumeIdentityResolver()
    # Register source as Disk 1, Volume SRC_VOL
    resolver.register_path_volume(img_path, volume_id="SRC_VOL", physical_disk_number=1)
    # Register destination as Disk 2, Volume DEST_VOL
    resolver.register_path_volume(dest_dir, volume_id="DEST_VOL", physical_disk_number=2)

    return manifest.image_path, dest_dir, resolver


def test_recovery_service_extracts_files_matching_hashes(
    recovery_test_env: tuple[Path, Path, FakeVolumeIdentityResolver],
) -> None:
    img_path, dest_dir, resolver = recovery_test_env

    # 1. Take cryptographic snapshot of source
    snapshot = ImageHashSnapshot(img_path)

    # 2. Scan image for candidates
    scanner = CarvingScanner()
    with DiskImageReader(img_path) as reader:
        resolver.register_device_volume(reader, volume_id="SRC_VOL", physical_disk_number=1)
        candidates = scanner.scan(reader)
        assert len(candidates) == 2

        # 3. Recover to separate destination
        service = RecoveryService(resolver=resolver)
        results = service.recover_candidates(
            device=reader,
            destination_directory=dest_dir,
            candidates=candidates,
        )

        assert len(results) == 2
        for r in results:
            assert r.is_successful
            assert r.hash_verified
            recovered_file = Path(r.destination_path)
            assert recovered_file.exists()
            assert recovered_file.stat().st_size == r.bytes_written

    # 4. Prove source was never modified
    assert snapshot.verify_unchanged()


def test_recovery_service_refuses_destination_on_source(
    recovery_test_env: tuple[Path, Path, FakeVolumeIdentityResolver],
) -> None:
    img_path, dest_dir, resolver = recovery_test_env

    scanner = CarvingScanner()
    with DiskImageReader(img_path) as reader:
        # Re-register destination on SAME volume as source
        resolver.register_device_volume(reader, volume_id="SAME_VOL", physical_disk_number=1)
        resolver.register_path_volume(dest_dir, volume_id="SAME_VOL", physical_disk_number=1)

        candidates = scanner.scan(reader)
        service = RecoveryService(resolver=resolver)

        with pytest.raises(DestinationOnSourceError):
            service.recover_candidates(
                device=reader,
                destination_directory=dest_dir,
                candidates=candidates,
            )


def test_recovery_service_handles_collision_renaming(
    recovery_test_env: tuple[Path, Path, FakeVolumeIdentityResolver],
) -> None:
    img_path, dest_dir, resolver = recovery_test_env

    scanner = CarvingScanner()
    with DiskImageReader(img_path) as reader:
        resolver.register_device_volume(reader, volume_id="SRC_VOL", physical_disk_number=1)
        candidates = scanner.scan(reader)
        service = RecoveryService(resolver=resolver)

        # First recovery run
        results_1 = service.recover_candidates(
            device=reader,
            destination_directory=dest_dir,
            candidates=candidates,
            collision_policy=CollisionPolicy.RENAME,
        )
        assert all(r.status == "success" for r in results_1)

        # Second recovery run to the same destination with RENAME policy
        results_2 = service.recover_candidates(
            device=reader,
            destination_directory=dest_dir,
            candidates=candidates,
            collision_policy=CollisionPolicy.RENAME,
        )
        assert all(r.status == "collision_renamed" for r in results_2)
        # Verify no files were overwritten; both sets exist
        for r in results_2:
            assert Path(r.destination_path).exists()


def test_recovery_service_skip_collision_excluded_from_capacity_check(tmp_path: Path) -> None:
    """SKIP collisions are excluded before summing required destination capacity."""
    img_path = tmp_path / "src.img"
    img_path.write_bytes(b"A" * 4096)

    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    (dest_dir / "existing.bin").write_bytes(b"already_here")

    resolver = FakeVolumeIdentityResolver()
    with DiskImageReader(img_path) as reader:
        resolver.register_device_volume(reader, volume_id="SRC_VOL", physical_disk_number=1)
        resolver.register_path_volume(dest_dir, volume_id="DEST_VOL", physical_disk_number=2)

        huge_existing = RecoveryCandidate(
            candidate_id="c_skip",
            filename="existing.bin",
            relative_path="existing.bin",
            extension="bin",
            size_bytes=500 * 1024 * 1024 * 1024,  # 500 GiB, would fail capacity if counted
            source_offset=0,
            source_method=RecoverySourceMethod.METADATA,
            status=CandidateStatus.METADATA_RECOVERED,
        )
        small_new = RecoveryCandidate(
            candidate_id="c_new",
            filename="small.bin",
            relative_path="small.bin",
            extension="bin",
            size_bytes=64,
            source_offset=0,
            source_method=RecoverySourceMethod.METADATA,
            status=CandidateStatus.METADATA_RECOVERED,
        )

        service = RecoveryService(resolver=resolver)
        with patch(
            "recoverx.services.recovery_service.check_destination_capacity",
            return_value=(True, None),
        ) as cap_mock:
            results = service.recover_candidates(
                device=reader,
                destination_directory=dest_dir,
                candidates=[huge_existing, small_new],
                collision_policy=CollisionPolicy.SKIP,
            )

        assert cap_mock.call_args.kwargs["required_bytes"] == 64
        assert cap_mock.call_args.kwargs["max_single_file_bytes"] == 64
        assert results[0].status == "skipped"
        assert results[1].status == "success"
        assert (dest_dir / "small.bin").read_bytes() == b"A" * 64


def test_candidate_reader_checks_resident_sector_size_safely() -> None:
    """candidate_reader safely guards invalid resident_sector_size and bounded read_at."""
    dev = MemoryBlockDevice(b"XYZ" + b"\x00" * 2048)
    cand_bad_sector = RecoveryCandidate(
        candidate_id="c_res",
        filename="tiny.txt",
        relative_path="tiny.txt",
        extension="txt",
        size_bytes=3,
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
        resident_mft_offset=0,
        resident_sector_size=0,  # Invalid sector size
    )
    # Invalid MFT signature at offset 0 raises NtfsFixupError with normalized 512 sector size
    # rather than crashing with negative offsets/division issues
    from recoverx.filesystems.ntfs.fixup import NtfsFixupError

    with pytest.raises(NtfsFixupError):
        read_resident_bytes(dev.read_at, cand_bad_sector)

    cand_contig = RecoveryCandidate(
        candidate_id="c_contig",
        filename="data.bin",
        relative_path="data.bin",
        extension="bin",
        size_bytes=1024,
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
    )
    assert read_candidate_preview_bytes(dev, cand_contig, max_bytes=3) == b"XYZ"
