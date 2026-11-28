"""Unit tests for M24 resource caps, destination checks, and M2/M11 aliasing."""

from __future__ import annotations

import hashlib
import shutil
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest

from recoverx.carving.validators.zip_ooxml import ZipValidator
from recoverx.config import AppConfig
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import (
    CandidateStatus,
    FileSystemType,
    RecoverySourceMethod,
)
from recoverx.filesystems.fat.fat_table import FatTableReader
from recoverx.filesystems.ntfs.attributes import parse_data_runs
from recoverx.infrastructure.storage.fault import FaultConfig, FaultInjectionReader
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.partitions.gpt import GPT_SIGNATURE, GptParser
from recoverx.services.destination_validator import check_destination_capacity
from recoverx.services.destination_writer import RecoveryDestinationWriter, RecoveryWriteError
from recoverx.services.device_triage_service import DeviceTriageService
from recoverx.services.disk_imaging_service import DiskImagingService, ImagingError
from recoverx.services.recovery_service import RecoveryService


def _make_backing_device(tmp_path: Path, data: bytes, name: str = "backing.img") -> DiskImageReader:
    p = tmp_path / name
    p.write_bytes(data)
    return DiskImageReader(p)


def test_fault_reader_address_aliasing_and_opt_in_triage(tmp_path: Path) -> None:
    """M2/M11: FaultInjectionReader simulates wraparound; DeviceTriageService probes opt-in."""
    base = bytearray(128 * 1024)
    base[0:512] = b"\xeb\x58\x90NTFS    " + b"\xab" * 499 + b"\x55\xaa"
    base[512:1024] = b"\xcd" * 512

    img_path = tmp_path / "small.img"
    img_path.write_bytes(bytes(base))

    with DiskImageReader(img_path) as raw:
        aliased = FaultInjectionReader(
            raw,
            FaultConfig(
                alias_modulo_bytes=65_536,
                reported_size_bytes=512 * 1024,
            ),
        )
        assert aliased.size_bytes == 512 * 1024
        assert aliased.read_at(65_536, 512) == base[0:512]
        assert aliased.read_at(65_536 + 512, 512) == base[512:1024]

        triage = DeviceTriageService()
        detected, msg = triage.detect_capacity_wraparound(aliased)
        assert detected is True
        assert "Suspected capacity wraparound" in msg
        assert "fake" not in msg.lower()

        zero_path = tmp_path / "zeros.img"
        zero_path.write_bytes(b"\x00" * (128 * 1024))
        with DiskImageReader(zero_path) as zero_dev:
            det_z, _ = triage.detect_capacity_wraparound(zero_dev)
            assert det_z is False


def test_fat_table_chain_length_cap_bounded(tmp_path: Path) -> None:
    """M24: Oversized chain requests short-circuit against max_chain_length."""
    raw = bytearray(64 * 1024)
    with _make_backing_device(tmp_path, bytes(raw), "fat_cap.img") as reader:
        tbl = FatTableReader(
            reader=reader,
            fat_offset_bytes=512,
            fat_size_bytes=4096,
            filesystem_type=FileSystemType.FAT32,
            total_clusters=100,
            max_chain_length=32,
        )
        all_free, bad = tbl.check_contiguous_chain(2, 10_000_000)
        assert all_free is False
        assert bad == [-1]


def test_gpt_partition_count_cap_rejects_excessive_entries(tmp_path: Path) -> None:
    """M24: Adversarial GPT declaring huge partition entry array is safely rejected."""
    sector_size = 512
    buf = bytearray(64 * sector_size)
    hdr = bytearray(92)
    hdr[0:8] = GPT_SIGNATURE
    hdr[8:12] = (0x00010000).to_bytes(4, "little")
    hdr[12:16] = (92).to_bytes(4, "little")
    hdr[24:32] = (1).to_bytes(8, "little")
    hdr[32:40] = (63).to_bytes(8, "little")
    hdr[40:48] = (34).to_bytes(8, "little")
    hdr[48:56] = (60).to_bytes(8, "little")
    hdr[72:80] = (2).to_bytes(8, "little")
    hdr[80:84] = (AppConfig().max_gpt_partitions + 100).to_bytes(4, "little")
    hdr[84:88] = (128).to_bytes(4, "little")
    crc = zlib.crc32(bytes(hdr)) & 0xFFFFFFFF
    hdr[16:20] = crc.to_bytes(4, "little")
    buf[sector_size : sector_size + 92] = hdr

    with _make_backing_device(tmp_path, bytes(buf), "bad_gpt.img") as reader:
        table = GptParser.parse(reader)
        assert table is None or table.entries == []


def test_ntfs_data_run_cap_respected() -> None:
    """M24: parse_data_runs caps iteration cleanly at configured max_runs."""
    raw_runs = b"\x11\x01\x01" * 50 + b"\x00"
    runs = parse_data_runs(raw_runs, max_clusters=1_000_000, max_runs=10)
    assert len(runs) == 10


def test_zip_validator_handles_truncated_oversized_entry_count(tmp_path: Path) -> None:
    """M24: ZIP declaring central entries above safety cap stays bounded."""
    eocd = (
        b"PK\x05\x06"
        + (0).to_bytes(2, "little")
        + (0).to_bytes(2, "little")
        + (65_535).to_bytes(2, "little")
        + (65_535).to_bytes(2, "little")
        + (0).to_bytes(4, "little")
        + (4).to_bytes(4, "little")
        + (0).to_bytes(2, "little")
    )
    payload = b"PK\x03\x04" + b"\x00" * 30 + eocd
    with _make_backing_device(tmp_path, payload, "zipcap.img") as reader:
        res = ZipValidator().validate(reader, 0)
        assert res.status in (CandidateStatus.SIGNATURE_MATCHED, CandidateStatus.TRUNCATED)


def test_destination_writer_detects_post_write_reread_mismatch(tmp_path: Path) -> None:
    """M24: DestinationWriter re-reads temp file and rejects corruption before replace."""
    data = b"RecoverX important bytes 12345"
    expected_sha = hashlib.sha256(data).hexdigest()
    cand = RecoveryCandidate(
        candidate_id="c-1",
        filename="doc.bin",
        relative_path="doc.bin",
        extension="bin",
        size_bytes=len(data),
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
        sha256_hash=expected_sha,
    )
    dest = tmp_path / "out" / "doc.bin"
    writer = RecoveryDestinationWriter(chunk_size_bytes=8)

    real_open = open
    calls = {"wb": 0, "rb": 0}

    class _TamperReadFile:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __enter__(self) -> _TamperReadFile:
            return self

        def __exit__(self, *args: object) -> None:
            self._inner.close()  # type: ignore[attr-defined]

        def read(self, n: int = -1) -> bytes:
            chunk = bytes(self._inner.read(n))  # type: ignore[attr-defined]
            if chunk:
                return b"X" * len(chunk)
            return chunk

    def fake_open(file: object, mode: str = "r", *args: object, **kwargs: object) -> object:
        f = real_open(file, mode, *args, **kwargs)  # type: ignore[call-overload]
        if ".recoverx_tmp_" in str(file):
            if "wb" in mode:
                calls["wb"] += 1
            elif "rb" in mode:
                calls["rb"] += 1
                return _TamperReadFile(f)
        return f

    with patch("builtins.open", side_effect=fake_open):
        res = writer.write_candidate(cand, dest, lambda off, ln: data[off : off + ln])

    assert calls["wb"] == 1
    assert calls["rb"] == 1
    assert not res.is_successful
    assert "mismatch" in (res.error_message or "").lower()
    assert not dest.exists()


def test_destination_capacity_and_filesystem_file_limit(tmp_path: Path) -> None:
    """M24: Services reject insufficient space and FAT32 >4GiB limits cleanly."""
    ok_small, err_small = check_destination_capacity(
        tmp_path, required_bytes=1024, max_single_file_bytes=512
    )
    assert ok_small is True
    assert err_small is None

    fake_usage = shutil.disk_usage(tmp_path)._replace(free=100)
    with patch(
        "recoverx.services.destination_validator.shutil.disk_usage", return_value=fake_usage
    ):
        ok_low, err_low = check_destination_capacity(tmp_path, required_bytes=2000)
        assert ok_low is False
        assert err_low is not None and "Insufficient destination free space" in err_low

    with patch(
        "recoverx.services.destination_validator.get_destination_fs_info",
        return_value=("FAT32", (4 * 1024**3) - 1),
    ):
        ok_fat32, err_fat32 = check_destination_capacity(
            tmp_path, required_bytes=100, max_single_file_bytes=5 * 1024**3
        )
        assert ok_fat32 is False
        assert err_fat32 is not None and "FAT32" in err_fat32

    src_img = tmp_path / "src.img"
    src_img.write_bytes(b"\x00" * 4096)
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    cand = RecoveryCandidate(
        candidate_id="big-1",
        filename="huge.bin",
        relative_path="huge.bin",
        extension="bin",
        size_bytes=512,
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
    )
    with DiskImageReader(src_img) as reader:
        svc = RecoveryService(resolver=FakeVolumeIdentityResolver())
        with (
            patch(
                "recoverx.services.destination_validator.shutil.disk_usage",
                return_value=fake_usage,
            ),
            pytest.raises(RecoveryWriteError, match="Insufficient destination free space"),
        ):
            svc.recover_candidates(reader, dest_dir, [cand])

        img_svc = DiskImagingService(resolver=FakeVolumeIdentityResolver())
        with (
            patch(
                "recoverx.services.destination_validator.get_destination_fs_info",
                return_value=("FAT32", 1024),
            ),
            pytest.raises(ImagingError, match="FAT32"),
        ):
            img_svc.acquire_image(reader, dest_dir / "out.img")
