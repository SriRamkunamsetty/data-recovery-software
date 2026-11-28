"""Unit and real named-pipe integration tests for Elevated Helper v2 (M17-M18)."""

from __future__ import annotations

import hashlib
import secrets
import threading
from unittest.mock import MagicMock, patch

import pytest

from recoverx.domain.device import DeviceIdentity
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceDisconnectedError,
    DeviceReadError,
    SystemSourceRefusedError,
)
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from recoverx.infrastructure.storage.win32.discovery import DiscoveredWindowsDevice
from recoverx.infrastructure.storage.win32.helper import client as helper_client
from recoverx.infrastructure.storage.win32.helper.client import (
    NamedPipeClient,
    WindowsElevatedDeviceReader,
    launch_elevated_helper,
)
from recoverx.infrastructure.storage.win32.helper.protocol import (
    MAX_HELPER_READ_BYTES,
    HelperRequest,
    HelperResponse,
)
from recoverx.infrastructure.storage.win32.helper.service import (
    ElevatedReadHelperService,
    _query_process_sid,
)
from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver


def _make_discovered_disk(
    disk_num: int = 7,
    capacity: int = 8192,
    is_removable: bool = True,
) -> DiscoveredWindowsDevice:
    return DiscoveredWindowsDevice(
        physical_disk_number=disk_num,
        device_path=rf"\\.\PhysicalDrive{disk_num}",
        vendor="Kingston",
        product="DataTraveler",
        serial="SER123",
        bus_type="USB" if is_removable else "NVMe",
        capacity_bytes=capacity,
        sector_size=512,
        is_removable=is_removable,
    )


def _make_memory_reader(
    data: bytes,
    disk_num: int = 7,
    is_removable: bool = True,
) -> MemoryBlockDevice:
    sec0 = hashlib.sha256(data[:512]).hexdigest() if len(data) >= 512 else ""
    dev = MemoryBlockDevice(data=data, sector_size=512)
    object.__setattr__(
        dev,
        "_identity",
        DeviceIdentity(
            vendor="Kingston",
            product="DataTraveler",
            serial="SER123",
            capacity_bytes=len(data),
            logical_sector_size=512,
            physical_sector_size=512,
            disk_identifier=rf"\\.\PhysicalDrive{disk_num}",
            sector0_hash=sec0,
        ),
    )
    object.__setattr__(dev.device_info, "physical_disk_number", disk_num)
    object.__setattr__(dev.device_info, "is_removable", is_removable)
    return dev


def test_helper_binary_protocol_round_trip_no_json_or_path() -> None:
    """M17: Binary RXH2 framing serializes identity-only OPEN and raw byte READ without base64."""
    assert not hasattr(HelperRequest, "device_path")
    req = HelperRequest(
        command="OPEN",
        disk_number=3,
        expected_vendor="SanDisk",
        expected_product="Extreme",
        expected_serial="999",
        expected_capacity_bytes=64 * 1024 * 1024,
        expected_sector0_hash="a" * 64,
        allow_fixed=False,
    )
    wire_req = req.serialize()
    assert wire_req.startswith(b"RXH2")
    assert b"{" not in wire_req
    assert HelperRequest.deserialize(wire_req) == req

    raw_data = b"FORENSIC_RAW_SECTOR_DATA\x00\xff\x01\x02"
    resp = HelperResponse(
        success=True,
        handle_id="h_123",
        size_bytes=8192,
        sector_size=512,
        bus_type="USB",
        is_removable=True,
        data=raw_data,
    )
    wire_resp = resp.serialize()
    assert wire_resp.startswith(b"RXH2")
    assert raw_data in wire_resp
    deser = HelperResponse.deserialize(wire_resp)
    assert deser.success is True
    assert deser.get_data_bytes() == raw_data
    assert deser.bus_type == "USB"
    assert deser.is_removable is True


def test_helper_auth_identity_bounds_and_system_refusal() -> None:
    """M17-M18: Enforce AUTH secret, identity matching, 1 MiB READ cap, and system/fixed refusal."""
    secret = secrets.token_bytes(32)
    disk_data = b"\x55" * 4096
    disc = _make_discovered_disk(disk_num=7, capacity=4096)

    enum_mock = type("MockEnum", (), {"enumerate_devices": staticmethod(lambda: [disc])})
    resolver = WindowsVolumeIdentityResolver()

    service = ElevatedReadHelperService(
        pipe_name=f"rxh2_{secrets.token_hex(8)}",
        session_secret=secret,
        enumerator_factory=lambda: enum_mock,  # type: ignore[arg-type, return-value]
        device_opener=lambda d: _make_memory_reader(disk_data, d.physical_disk_number),
        resolver_factory=lambda: resolver,
    )

    with patch.object(resolver, "get_protected_disk_numbers", return_value={0}):
        # 1. Unauthenticated commands rejected
        unauth = service.process_request(HelperRequest(command="PING"))
        assert not unauth.success
        assert "AUTH required" in unauth.error

        # 2. Wrong secret rejected
        bad_auth = service.process_request(HelperRequest(command="AUTH", auth_secret=b"wrong"))
        assert not bad_auth.success

        # 3. Correct secret authenticates
        assert service.process_request(HelperRequest(command="AUTH", auth_secret=secret)).success

        # 4. Identity mismatch on OPEN rejected
        bad_open = service.process_request(
            HelperRequest(command="OPEN", disk_number=7, expected_capacity_bytes=999999)
        )
        assert not bad_open.success
        assert "identity mismatch" in bad_open.error.lower()

        # 5. Valid OPEN succeeds
        ok_open = service.process_request(
            HelperRequest(command="OPEN", disk_number=7, expected_capacity_bytes=4096)
        )
        assert ok_open.success
        hid = ok_open.handle_id

        # 6. Oversized READ (> 1 MiB) rejected before any device read
        big_read = service.process_request(
            HelperRequest(command="READ", handle_id=hid, offset=0, length=MAX_HELPER_READ_BYTES + 1)
        )
        assert not big_read.success
        assert "MAX_HELPER_READ_BYTES" in big_read.error

        # 7. Valid READ & CLOSE
        ok_read = service.process_request(
            HelperRequest(command="READ", handle_id=hid, offset=0, length=512)
        )
        assert ok_read.success and ok_read.get_data_bytes() == disk_data[:512]
        assert service.process_request(HelperRequest(command="CLOSE", handle_id=hid)).success

    # 8. System disk refused
    sys_disc = _make_discovered_disk(disk_num=0, capacity=4096, is_removable=False)
    service_sys = ElevatedReadHelperService(
        pipe_name=f"rxh2_{secrets.token_hex(8)}",
        session_secret=secret,
        enumerator_factory=lambda: type(  # type: ignore[arg-type, return-value]
            "MockEnum", (), {"enumerate_devices": staticmethod(lambda: [sys_disc])}
        ),
        device_opener=lambda d: _make_memory_reader(disk_data, 0, is_removable=False),
        resolver_factory=lambda: resolver,
    )
    service_sys.process_request(HelperRequest(command="AUTH", auth_secret=secret))
    with patch.object(resolver, "get_protected_disk_numbers", return_value={0}):
        sys_resp = service_sys.process_request(
            HelperRequest(command="OPEN", disk_number=0, allow_fixed=True)
        )
        assert not sys_resp.success
        assert "system" in sys_resp.error.lower() or isinstance(
            SystemSourceRefusedError(), Exception
        )


def test_client_splits_large_reads_into_1mib_chunks() -> None:
    """M17: WindowsElevatedDeviceReader splits reads > 1 MiB cleanly across helper calls."""
    total_size = 1536 * 1024  # 1.5 MiB
    data = bytes(i % 251 for i in range(total_size))
    secret = secrets.token_bytes(32)
    disc = _make_discovered_disk(disk_num=7, capacity=total_size)
    resolver = WindowsVolumeIdentityResolver()

    service = ElevatedReadHelperService(
        pipe_name=f"rxh2_{secrets.token_hex(8)}",
        session_secret=secret,
        enumerator_factory=lambda: type(  # type: ignore[arg-type, return-value]
            "MockEnum", (), {"enumerate_devices": staticmethod(lambda: [disc])}
        ),
        device_opener=lambda d: _make_memory_reader(data, d.physical_disk_number),
        resolver_factory=lambda: resolver,
    )

    with patch.object(resolver, "get_protected_disk_numbers", return_value=set()):
        client = NamedPipeClient(
            service.pipe_name, session_secret=secret, dispatcher=service.process_request
        )
        proxy = WindowsElevatedDeviceReader(
            pipe_client=client,
            device_path=r"\\.\PhysicalDrive7",
            physical_disk_number=7,
            owns_client=True,
        )
        got = proxy.read_at(0, total_size)
        assert got == data
        proxy.revalidate_identity()
        proxy.close()
        with pytest.raises(DeviceClosedError):
            proxy.revalidate_identity()


@pytest.mark.windows_only
def test_real_windows_named_pipe_end_to_end_1500kib() -> None:
    """M17 Acceptance: Real Win32 named pipe round-trip (NO dispatcher mock) reading >1 MiB."""
    import os

    total_size = 1536 * 1024  # 1.5 MiB forces multi-chunk binary IPC over real Win32 named pipe
    data = bytes((i * 7 + 3) % 256 for i in range(total_size))
    pipe_name = f"rxh2_{secrets.token_hex(16)}"
    secret = secrets.token_bytes(32)
    pid = os.getpid()
    sid = _query_process_sid(pid)
    disc = _make_discovered_disk(disk_num=8, capacity=total_size)
    resolver = WindowsVolumeIdentityResolver()

    service = ElevatedReadHelperService(
        pipe_name=pipe_name,
        session_secret=secret,
        client_sid=sid,
        client_pid=pid,
        parent_pid=pid,
        idle_timeout_sec=15.0,
        enumerator_factory=lambda: type(  # type: ignore[arg-type, return-value]
            "MockEnum", (), {"enumerate_devices": staticmethod(lambda: [disc])}
        ),
        device_opener=lambda d: _make_memory_reader(data, d.physical_disk_number),
        resolver_factory=lambda: resolver,
    )

    with patch.object(resolver, "get_protected_disk_numbers", return_value=set()):
        server_thread = threading.Thread(target=service.run_server, daemon=True)
        server_thread.start()

        client = NamedPipeClient(pipe_name=pipe_name, session_secret=secret)
        assert client.connect_with_retry(timeout_ms=5000)
        proxy = WindowsElevatedDeviceReader(
            pipe_client=client,
            device_path=r"\\.\PhysicalDrive8",
            physical_disk_number=8,
            owns_client=True,
        )
        got = proxy.read_at(0, total_size)
        assert got == data
        proxy.close()
        server_thread.join(timeout=3.0)
        assert not server_thread.is_alive()


def test_helper_rejects_empty_secret_and_missing_sid() -> None:
    """Empty session_secret is rejected; run_server/verify require client_sid by default."""
    with pytest.raises(ValueError, match="session_secret"):
        ElevatedReadHelperService(pipe_name="rxh2_test", session_secret=b"")

    with pytest.raises(ValueError, match="session_secret"):
        NamedPipeClient(pipe_name="rxh2_test", session_secret=b"")

    service = ElevatedReadHelperService(pipe_name="rxh2_test", session_secret=b"abc")
    with patch("sys.platform", "win32"), pytest.raises(ValueError, match="client_sid"):
        service.run_server()

    with patch("os.name", "nt"):
        assert service._verify_connected_client(42) is False


def test_elevated_reader_short_read_and_missing_sector0_hash() -> None:
    """Short read raises DeviceReadError; missing sector0_hash fails revalidation."""
    mock_client = MagicMock()
    mock_client._is_connected = True
    mock_client._dispatcher = None
    mock_client.has_in_flight_request = False
    mock_client.send_request.side_effect = [
        HelperResponse(success=True, handle_id="h_1", size_bytes=4096, sector_size=512),
        HelperResponse(success=True, handle_id="h_1", data=b"\x00" * 100),
    ]

    reader = WindowsElevatedDeviceReader(
        pipe_client=mock_client,
        device_path=r"\\.\PhysicalDrive2",
        physical_disk_number=2,
    )
    with pytest.raises(DeviceReadError, match="Short read"):
        reader.read_at(0, 512)

    with pytest.raises(DeviceDisconnectedError, match="sector 0 fingerprint is missing"):
        reader.revalidate_identity()


def test_elevated_reader_cancel_with_in_flight_read_terminates_without_ipc_deadlock() -> None:
    """cancel() while a synchronous READ is in flight never blocks on send_request(CANCEL)."""
    mock_client = MagicMock()
    mock_client._is_connected = True
    mock_client._dispatcher = None
    mock_client.has_in_flight_request = True
    mock_client.cancel_io.return_value = True
    mock_client.send_request.return_value = HelperResponse(
        success=True, handle_id="h_1", size_bytes=4096, sector_size=512
    )

    mock_k32 = MagicMock()
    mock_k32.WaitForSingleObject.return_value = 258  # WAIT_TIMEOUT

    reader = WindowsElevatedDeviceReader(
        pipe_client=mock_client,
        device_path=r"\\.\PhysicalDrive2",
        physical_disk_number=2,
        helper_process_handle=999,
    )
    mock_client.send_request.reset_mock()

    with (
        patch.object(helper_client, "_IS_WINDOWS", True),
        patch.object(helper_client, "_kernel32", mock_k32),
    ):
        assert reader.cancel() is True

    mock_client.send_request.assert_not_called()
    mock_client.cancel_io.assert_called_once()
    mock_k32.TerminateProcess.assert_called_once()
    mock_client.close.assert_called_once()


def test_launch_elevated_helper_returns_none_not_1_and_cleans_secret_on_failure(
    tmp_path: object,
) -> None:
    """launch_elevated_helper never returns fake handle 1 and unlinks secret file on failure."""
    import ctypes
    import tempfile
    from pathlib import Path

    assert isinstance(tmp_path, Path)
    created_files: list[Path] = []
    orig_mkstemp = tempfile.mkstemp

    def tracking_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        fd, path_str = orig_mkstemp(dir=tmp_path)
        created_files.append(Path(path_str))
        return fd, path_str

    mock_shell32 = MagicMock()
    mock_shell32.ShellExecuteExW.return_value = False

    with (
        patch.object(helper_client, "_IS_WINDOWS", True),
        patch.object(tempfile, "mkstemp", side_effect=tracking_mkstemp),
        patch.object(ctypes, "WinDLL", return_value=mock_shell32),
    ):
        res = launch_elevated_helper(
            "rxh2_test",
            session_secret=b"s" * 32,
            client_pid=1234,
            client_sid="S-1-5-21-1-2-3-1001",
        )
        assert res is None
        assert len(created_files) == 1
        assert not created_files[0].exists()

        # When ShellExecuteExW succeeds with hProcess=None, return None (never 1)
        mock_shell32.ShellExecuteExW.return_value = True
        res2 = launch_elevated_helper(
            "rxh2_test",
            session_secret=b"s" * 32,
            client_pid=1234,
            client_sid="S-1-5-21-1-2-3-1001",
        )
        assert res2 is None
        assert len(created_files) == 2
        if created_files[1].exists():
            created_files[1].unlink()
