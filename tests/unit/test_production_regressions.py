"""Regression tests for critical production fixes across CLI, triage, carving, Win32, and UI."""

from __future__ import annotations

import ctypes
import struct
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from recoverx.carving.validators.jpeg import JpegValidator
from recoverx.cli import _default_resolver, _open_source_device
from recoverx.domain.enums import (
    CandidateStatus,
    DeviceTriageStatus,
    FileSystemType,
)
from recoverx.domain.partition import PartitionInfo
from recoverx.infrastructure.storage.base import DeviceAccessDeniedError
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.infrastructure.storage.win32.helper.service import (
    _build_restricted_security_attributes,
    _read_framed_pipe,
    _write_framed_pipe,
)
from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver
from recoverx.partitions.analyzer import PartitionAnalyzer
from recoverx.partitions.models import (
    PartitionAnalysisResult,
    PartitionTableType,
    VolumeCandidate,
)
from recoverx.services.device_triage_service import DeviceTriageService
from recoverx.services.scan_coordinator import ScanCoordinator


def _build_mbr_disk_with_partition(
    part_start_sector: int, part_sectors: int, part_type: int
) -> bytearray:
    """Build a minimal MBR disk image with one partition entry."""
    total_size = (part_start_sector + part_sectors) * 512
    buf = bytearray(total_size)
    entry = struct.pack(
        "<BBBBBBBBII",
        0x00,
        0x00,
        0x02,
        0x00,
        part_type,
        0x00,
        0x02,
        0x00,
        part_start_sector,
        part_sectors,
    )
    buf[446:462] = entry
    buf[510:512] = b"\x55\xaa"
    return buf


def test_cli_default_resolver_and_physical_drive_routing(tmp_path: Path) -> None:
    """CLI picks Windows resolver on win32 and falls back to elevated pipe for raw drives."""
    with patch("recoverx.cli.platform.system", return_value="Windows"):
        assert isinstance(_default_resolver(), WindowsVolumeIdentityResolver)
    with patch("recoverx.cli.platform.system", return_value="Linux"):
        assert isinstance(_default_resolver(), FakeVolumeIdentityResolver)

    mock_client = MagicMock()
    mock_client.connect.return_value = False
    mock_client.connect_with_retry.return_value = True

    with (
        patch(
            "recoverx.cli.WindowsRawDeviceReader",
            side_effect=DeviceAccessDeniedError("Access denied"),
        ),
        patch("recoverx.cli.NamedPipeClient", return_value=mock_client) as pipe_cls,
        patch("recoverx.cli.launch_elevated_helper") as launch_fn,
        patch("recoverx.cli.WindowsElevatedDeviceReader") as elevated_cls,
    ):
        _open_source_device(r"\\.\PhysicalDrive1")
        pipe_name = pipe_cls.call_args[0][0]
        assert pipe_name.startswith("recoverx_read_helper_")
        launch_fn.assert_called_once_with(pipe_name)
        mock_client.connect_with_retry.assert_called_once()
        elevated_cls.assert_called_once()


def test_device_triage_detects_ntfs_and_partition_bitlocker() -> None:
    """DeviceTriageService detects NTFS partitions and BitLocker headers at partition offsets."""
    # 1. NTFS at partition offset (sector 2048)
    buf_ntfs = _build_mbr_disk_with_partition(
        part_start_sector=2048, part_sectors=4096, part_type=0x07
    )
    p_off = 2048 * 512
    buf_ntfs[p_off : p_off + 11] = b"\xeb\x52\x90NTFS    "
    struct.pack_into("<H", buf_ntfs, p_off + 11, 512)
    buf_ntfs[p_off + 13] = 8
    struct.pack_into("<Q", buf_ntfs, p_off + 40, 4095)
    struct.pack_into("<q", buf_ntfs, p_off + 48, 4)
    struct.pack_into("<q", buf_ntfs, p_off + 56, 8)
    buf_ntfs[p_off + 64] = 0xF6
    buf_ntfs[p_off + 510 : p_off + 512] = b"\x55\xaa"

    triage_ntfs = DeviceTriageService().triage_device(MemoryBlockDevice(bytes(buf_ntfs)))
    assert triage_ntfs.status == DeviceTriageStatus.SUPPORTED_FILESYSTEM

    # 2. BitLocker at partition offset (sector 2048), not sector 0
    buf_fve = _build_mbr_disk_with_partition(
        part_start_sector=2048, part_sectors=256, part_type=0x07
    )
    buf_fve[p_off : p_off + 11] = b"\xeb\x58\x90-FVE-FS-"
    triage_fve = DeviceTriageService().triage_device(MemoryBlockDevice(bytes(buf_fve)))
    assert triage_fve.status == DeviceTriageStatus.ENCRYPTED_VOLUME


def test_scan_coordinator_no_duplicate_partition_scans() -> None:
    """ScanCoordinator scans each partition once even when volume_candidates mirrors partitions."""
    dev = MemoryBlockDevice(b"\x00" * (4096 * 512))
    part = PartitionInfo(
        partition_number=1,
        start_sector=2048,
        sector_count=2048,
        sector_size=512,
        partition_type_or_guid="0x07",
    )
    vc = VolumeCandidate(
        start_sector=2048,
        sector_count=2048,
        sector_size=512,
        filesystem_type=FileSystemType.NTFS,
        detection_source="MBR",
    )
    fake_analysis = PartitionAnalysisResult(
        table_type=PartitionTableType.MBR,
        partitions=[part],
        volume_candidates=[vc],
    )

    coord = ScanCoordinator()
    with (
        patch.object(PartitionAnalyzer, "analyze", return_value=fake_analysis),
        patch(
            "recoverx.filesystems.ntfs.parser.NtfsFileSystem.detect",
            return_value=True,
        ),
        patch(
            "recoverx.filesystems.ntfs.parser.NtfsFileSystem.recover_candidates",
            return_value=[],
        ) as rec_mock,
    ):
        coord.coordinate_scan(dev, enable_carving=False, scan_lost_volumes=False)

    assert rec_mock.call_count == 1


def test_jpeg_validator_terminates_on_unexpected_marker() -> None:
    """JpegValidator stops entropy scan at an unexpected marker and marks TRUNCATED."""
    payload = (
        b"\xff\xd8"  # SOI
        b"\xff\xda\x00\x04\x00\x00"  # SOS (header len 4)
        b"\x11\x22\x33"  # entropy bytes
        b"\xff\xe0"  # unexpected marker inside entropy stream at offset 11
        b"\x44\x55\xff\xd9"
    )
    dev = MemoryBlockDevice(payload)
    res = JpegValidator().validate(dev, header_offset=0, max_search_bytes=len(payload))
    assert res.status == CandidateStatus.TRUNCATED
    assert res.size_bytes == 11


def test_win32_helper_security_attributes_and_framed_pipe() -> None:
    """Framed pipe helpers round-trip >64 KiB payloads and restricted ACLs build on Windows."""
    if sys.platform == "win32":
        sa, sd_ptr = _build_restricted_security_attributes()
        assert sa is not None
        assert sd_ptr is not None
        ctypes.windll.kernel32.LocalFree(sd_ptr)

    wire_buffer = bytearray()

    class _FakeKernel32:
        def __init__(self) -> None:
            self.read_pos = 0

        def WriteFile(  # noqa: N802
            self, _h: Any, data: bytes, length: int, written_ptr: Any, _ov: Any
        ) -> int:
            chunk = data[: min(length, 16384)]
            wire_buffer.extend(chunk)
            written_ptr._obj.value = len(chunk)
            return 1

        def ReadFile(  # noqa: N802
            self, _h: Any, buf: Any, length: int, read_ptr: Any, _ov: Any
        ) -> int:
            avail = len(wire_buffer) - self.read_pos
            if avail <= 0:
                read_ptr._obj.value = 0
                return 0
            n = min(length, avail, 8192)
            buf[:n] = bytes(wire_buffer[self.read_pos : self.read_pos + n])
            self.read_pos += n
            read_ptr._obj.value = n
            return 1

    fk = _FakeKernel32()
    large_payload = b"A" * (128 * 1024 + 37)
    assert _write_framed_pipe(1, large_payload, kernel32=fk)
    recovered = _read_framed_pipe(1, kernel32=fk)
    assert recovered == large_payload
