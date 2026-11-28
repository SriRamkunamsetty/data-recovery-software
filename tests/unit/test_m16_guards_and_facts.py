"""Unit tests for M16 Win32 allowlist guards, honest device facts, and disk/work-dir refusals."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from recoverx.config import default_work_directory
from recoverx.domain.enums import DeviceTriageStatus
from recoverx.infrastructure.persistence.db import DatabaseManager
from recoverx.infrastructure.storage.base import (
    FixedDiskConfirmationRequiredError,
    SystemSourceRefusedError,
)
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from recoverx.infrastructure.storage.resolver import (
    DestinationOnSourceError,
    FakeVolumeIdentityResolver,
)
from recoverx.infrastructure.storage.win32 import api
from recoverx.infrastructure.storage.win32.api import (
    win32_create_file,
    win32_device_io_control,
)
from recoverx.infrastructure.storage.win32.constants import (
    FILE_SHARE_READ,
    GENERIC_READ,
    GENERIC_WRITE,
    OPEN_EXISTING,
)
from recoverx.infrastructure.storage.win32.discovery import (
    DiscoveredWindowsDevice,
    WindowsDeviceEnumerator,
)
from recoverx.infrastructure.storage.win32.helper.client import (
    WindowsElevatedDeviceReader,
)
from recoverx.infrastructure.storage.win32.helper.protocol import HelperResponse
from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader
from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver
from recoverx.presentation.device_view import describe
from recoverx.services.session_service import SessionService


@pytest.mark.parametrize(
    "bad_access",
    [
        0x10000000,  # GENERIC_ALL
        0x40000000,  # GENERIC_WRITE
        GENERIC_READ | GENERIC_WRITE,
        0x00000002,  # FILE_WRITE_DATA
        0x00000004,  # FILE_APPEND_DATA
        0x00010000,  # DELETE
        0x00040000,  # WRITE_DAC
    ],
)
def test_win32_create_file_rejects_unapproved_access_masks(bad_access: int) -> None:
    """CLAUDE.md Rules 1 & 9: Every non-GENERIC_READ access mask is rejected before OS call."""
    mock_k32 = MagicMock()
    with (
        patch.object(api, "_IS_WINDOWS", True),
        patch.object(api, "_kernel32", mock_k32),
        pytest.raises(ValueError, match="FATAL SAFETY VIOLATION"),
    ):
        win32_create_file(
            path=r"\\.\PhysicalDrive1",
            desired_access=bad_access,
            share_mode=FILE_SHARE_READ,
            creation_disposition=OPEN_EXISTING,
            flags_and_attributes=0,
        )
    mock_k32.CreateFileW.assert_not_called()


def test_win32_create_file_rejects_bad_disposition_share_and_path() -> None:
    """Reject wrong creation disposition, unapproved share flags, and non-device paths."""
    mock_k32 = MagicMock()
    with (
        patch.object(api, "_IS_WINDOWS", True),
        patch.object(api, "_kernel32", mock_k32),
    ):
        with pytest.raises(ValueError, match="OPEN_EXISTING"):
            win32_create_file(r"\\.\PhysicalDrive1", GENERIC_READ, FILE_SHARE_READ, 2, 0)

        with pytest.raises(ValueError, match="share_mode"):
            win32_create_file(r"\\.\PhysicalDrive1", GENERIC_READ, 0x00000004, OPEN_EXISTING, 0)

        with pytest.raises(ValueError, match="path"):
            win32_create_file(
                r"C:\Windows\System32\ntoskrnl.exe", GENERIC_READ, 0, OPEN_EXISTING, 0
            )

    mock_k32.CreateFileW.assert_not_called()


def test_win32_device_io_control_rejects_unallowlisted_ioctl() -> None:
    """CLAUDE.md Rule 9: Unlisted IOCTLs (such as FSCTL_LOCK_VOLUME) raise before OS call."""
    mock_k32 = MagicMock()
    with (
        patch.object(api, "_IS_WINDOWS", True),
        patch.object(api, "_kernel32", mock_k32),
        pytest.raises(ValueError, match="WIN32_ALLOWLIST"),
    ):
        win32_device_io_control(42, 0x00090018)  # FSCTL_LOCK_VOLUME
    mock_k32.DeviceIoControl.assert_not_called()


def test_honest_unknown_device_facts_when_properties_unreadable() -> None:
    """Rule 13: Unreadable properties must report 'Unknown'/None, never fake USB defaults."""
    with (
        patch("recoverx.infrastructure.storage.win32.reader.win32_create_file", return_value=10),
        patch("recoverx.infrastructure.storage.win32.reader.win32_close_handle"),
        patch.object(WindowsRawDeviceReader, "_query_geometry", return_value=(4096, 512)),
        patch(
            "recoverx.infrastructure.storage.win32.discovery.query_storage_device_descriptor",
            return_value=("Unknown", "Unknown", "", "Unknown", None),
        ),
        patch("recoverx.infrastructure.storage.win32.reader.win32_seek"),
        patch(
            "recoverx.infrastructure.storage.win32.reader.win32_read_file",
            return_value=b"\x00" * 512,
        ),
    ):
        reader = WindowsRawDeviceReader(r"\\.\PhysicalDrive2", physical_disk_number=2)
        assert reader.identity.vendor == "Unknown"
        assert reader.device_info.bus_type == "Unknown"
        assert reader.device_info.is_removable is None
        assert reader.device_info.triage_status == DeviceTriageStatus.UNKNOWN

    mock_client = MagicMock()
    mock_client._is_connected = True
    mock_client.send_request.return_value = HelperResponse(
        success=True,
        handle_id="h_1",
        size_bytes=4096,
        sector_size=512,
    )
    elev_reader = WindowsElevatedDeviceReader(
        pipe_client=mock_client,
        device_path=r"\\.\PhysicalDrive2",
        physical_disk_number=2,
    )
    assert elev_reader.device_info.bus_type == "Unknown"
    assert elev_reader.device_info.is_removable is None
    assert elev_reader.device_info.triage_status == DeviceTriageStatus.UNKNOWN

    row = describe(
        DiscoveredWindowsDevice(
            physical_disk_number=2,
            device_path=r"\\.\PhysicalDrive2",
            vendor="Unknown",
            product="PhysicalDrive2",
            serial="",
            bus_type="Unknown",
            capacity_bytes=4096,
            sector_size=512,
            is_removable=None,
        )
    )
    assert row.kind == "Unknown"
    assert WindowsDeviceEnumerator()._query_device_descriptor(-1) == (
        "Unknown",
        "Unknown",
        "",
        "Unknown",
        None,
    )


def test_system_and_fixed_disk_refusal_and_work_directory_check(tmp_path: Path) -> None:
    """Refuse system/boot disks, fixed disks without confirmation, and work dirs on source."""
    win_resolver = WindowsVolumeIdentityResolver()
    with (
        patch.object(win_resolver, "get_protected_disk_numbers", return_value={0}),
        pytest.raises(SystemSourceRefusedError, match="Windows system"),
    ):
        win_resolver.validate_source_disk_safety(
            disk_number=0, is_removable=False, allow_fixed=True
        )

    with (
        patch.object(win_resolver, "get_protected_disk_numbers", return_value={0}),
        pytest.raises(FixedDiskConfirmationRequiredError),
    ):
        win_resolver.validate_source_disk_safety(
            disk_number=1, is_removable=False, allow_fixed=False
        )

    # Work directory / DB on same physical disk as source is refused on create_session
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    db = DatabaseManager(db_dir / "recoverx.db")
    fake_resolver = FakeVolumeIdentityResolver()
    dev = MemoryBlockDevice(b"\x00" * 4096)
    fake_resolver.register_device_volume(dev, "SRC_VOL", physical_disk_number=1)
    fake_resolver.register_path_volume(db_dir, "SRC_VOL", physical_disk_number=1)
    fake_resolver.register_path_volume(work_dir, "OTHER_VOL", physical_disk_number=2)

    svc = SessionService(db, resolver=fake_resolver, work_directory=work_dir)
    with pytest.raises(DestinationOnSourceError, match=r"SAME VOLUME|SAME PHYSICAL DISK"):
        svc.create_session("src.img", dev)
    db.close()


def test_default_work_directory_uses_platform_app_data() -> None:
    """CLAUDE.md Rule 2 / M1: Default work directory uses LOCALAPPDATA on Windows."""
    if os.name == "nt":
        with patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\Test\AppData\Local"}):
            assert default_work_directory() == Path(r"C:\Users\Test\AppData\Local\RecoverX")
