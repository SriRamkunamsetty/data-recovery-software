"""Elevated background service for read-only disk access over a hardened local named pipe."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hmac
import logging
import os
import secrets
import struct
import sys
import threading
import time
import uuid
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

from recoverx.domain.device import DeviceIdentity
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    ReadOnlyBlockDevice,
)
from recoverx.infrastructure.storage.win32.api import _kernel32
from recoverx.infrastructure.storage.win32.constants import (
    FILE_FLAG_FIRST_PIPE_INSTANCE,
    INVALID_HANDLE_VALUE,
    NMPWAIT_USE_DEFAULT_WAIT,
    PIPE_ACCESS_DUPLEX,
    PIPE_REJECT_REMOTE_CLIENTS,
    PIPE_WAIT,
)
from recoverx.infrastructure.storage.win32.discovery import (
    DiscoveredWindowsDevice,
    WindowsDeviceEnumerator,
)
from recoverx.infrastructure.storage.win32.helper.protocol import (
    MAX_HELPER_READ_BYTES,
    HelperRequest,
    HelperResponse,
)
from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader
from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver

logger = logging.getLogger(__name__)

_MAX_PIPE_FRAME_BYTES = MAX_HELPER_READ_BYTES + 64 * 1024


class _SecurityAttributes(ctypes.Structure):
    """Win32 SECURITY_ATTRIBUTES structure."""

    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


def _build_restricted_security_attributes(
    client_sid: str | None = None,
) -> tuple[_SecurityAttributes | None, Any]:
    """Build a SECURITY_ATTRIBUTES granting access only to client SID (or Owner), Admins, SYSTEM."""
    if os.name != "nt" or _kernel32 is None:
        return None, None
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        sd_ptr = ctypes.c_void_p()
        user_ace = client_sid if client_sid and client_sid.startswith("S-1-") else "OW"
        sddl = f"D:(A;;GA;;;{user_ace})(A;;GA;;;BA)(A;;GA;;;SY)"
        ok = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            ctypes.c_wchar_p(sddl),
            wintypes.DWORD(1),
            ctypes.byref(sd_ptr),
            None,
        )
        if not ok or not sd_ptr.value:
            return None, None
        sa = _SecurityAttributes(
            nLength=ctypes.sizeof(_SecurityAttributes),
            lpSecurityDescriptor=sd_ptr.value,
            bInheritHandle=False,
        )
        return sa, sd_ptr
    except Exception:
        return None, None


def _write_exact_pipe(pipe_handle: Any, data: bytes, kernel32: Any = _kernel32) -> bool:
    """Write all bytes in `data` to a Win32 pipe handle."""
    if kernel32 is None:
        return False
    view = memoryview(data)
    written_total = 0
    while written_total < len(data):
        chunk = bytes(view[written_total:])
        bytes_written = wintypes.DWORD(0)
        ok = kernel32.WriteFile(
            pipe_handle,
            chunk,
            len(chunk),
            ctypes.byref(bytes_written),
            None,
        )
        if not ok or bytes_written.value == 0:
            return False
        written_total += int(bytes_written.value)
    return True


def _read_exact_pipe(pipe_handle: Any, length: int, kernel32: Any = _kernel32) -> bytes | None:
    """Read exactly `length` bytes from a Win32 pipe handle, or return None on EOF/error."""
    if kernel32 is None or length < 0:
        return None
    chunks: list[bytes] = []
    remaining = length
    while remaining > 0:
        buf = ctypes.create_string_buffer(min(remaining, 256 * 1024))
        bytes_read = wintypes.DWORD(0)
        ok = kernel32.ReadFile(
            pipe_handle,
            buf,
            len(buf),
            ctypes.byref(bytes_read),
            None,
        )
        if not ok or bytes_read.value == 0:
            return None
        chunks.append(buf.raw[: int(bytes_read.value)])
        remaining -= int(bytes_read.value)
    return b"".join(chunks)


def _write_framed_pipe(pipe_handle: Any, payload: bytes, kernel32: Any = _kernel32) -> bool:
    """Write a 4-byte little-endian length-prefixed frame to a Win32 pipe handle."""
    header = struct.pack("<I", len(payload))
    return _write_exact_pipe(pipe_handle, header + payload, kernel32=kernel32)


def _read_framed_pipe(pipe_handle: Any, kernel32: Any = _kernel32) -> bytes | None:
    """Read a 4-byte little-endian length-prefixed frame from a Win32 pipe handle."""
    header = _read_exact_pipe(pipe_handle, 4, kernel32=kernel32)
    if header is None or len(header) != 4:
        return None
    (length,) = struct.unpack("<I", header)
    if length == 0 or length > _MAX_PIPE_FRAME_BYTES:
        return None
    return _read_exact_pipe(pipe_handle, length, kernel32=kernel32)


def _query_process_sid(pid: int) -> str | None:
    """Resolve the Windows SID string of a process ID via OpenProcessToken."""
    if os.name != "nt" or pid <= 0:
        return None
    process_query_limited_info = 0x1000
    token_query = 0x0008
    token_user_class = 1
    kernel32 = _kernel32
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    proc_handle = kernel32.OpenProcess(process_query_limited_info, False, wintypes.DWORD(pid))
    if not proc_handle:
        return None
    tok_handle = wintypes.HANDLE()
    sid_str_ptr = wintypes.LPWSTR()
    try:
        if not advapi32.OpenProcessToken(proc_handle, token_query, ctypes.byref(tok_handle)):
            return None
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(tok_handle, token_user_class, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            tok_handle, token_user_class, buf, needed.value, ctypes.byref(needed)
        ):
            return None
        # TOKEN_USER starts with SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }
        sid_ptr = ctypes.c_void_p.from_buffer(buf).value
        if not sid_ptr:
            return None
        if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr), ctypes.byref(sid_str_ptr)):
            return None
        return sid_str_ptr.value
    finally:
        if sid_str_ptr.value:
            kernel32.LocalFree(ctypes.cast(sid_str_ptr, ctypes.c_void_p))
        if tok_handle.value:
            kernel32.CloseHandle(tok_handle)
        kernel32.CloseHandle(wintypes.HANDLE(proc_handle))


def _identity_matches_request(
    discovered: DiscoveredWindowsDevice,
    opened: ReadOnlyBlockDevice,
    req: HelperRequest,
) -> bool:
    """Validate that both discovered and opened device match the client-requested identity."""
    if discovered.physical_disk_number != req.disk_number:
        return False
    expected = DeviceIdentity(
        vendor=req.expected_vendor or opened.identity.vendor,
        product=req.expected_product or opened.identity.product,
        serial=req.expected_serial or opened.identity.serial,
        capacity_bytes=req.expected_capacity_bytes or opened.size_bytes,
        logical_sector_size=opened.logical_sector_size,
        physical_sector_size=opened.logical_sector_size,
        disk_identifier=opened.identity.disk_identifier,
        sector0_hash=req.expected_sector0_hash,
    )
    if req.expected_capacity_bytes > 0 and opened.size_bytes != req.expected_capacity_bytes:
        return False
    if (
        req.expected_serial
        and opened.identity.serial
        and req.expected_serial != opened.identity.serial
    ):
        return False
    return opened.identity.matches(expected)


class ElevatedReadHelperService:
    """Hardened elevated worker managing read-only raw disk handles over a private local pipe."""

    def __init__(
        self,
        pipe_name: str,
        session_secret: bytes | None = None,
        client_sid: str | None = None,
        client_pid: int | None = None,
        parent_pid: int | None = None,
        idle_timeout_sec: float = 300.0,
        enumerator_factory: Callable[[], WindowsDeviceEnumerator] | None = None,
        device_opener: Callable[[DiscoveredWindowsDevice], ReadOnlyBlockDevice] | None = None,
        resolver_factory: Callable[[], WindowsVolumeIdentityResolver] | None = None,
        *,
        allow_unverified_client: bool = False,
    ) -> None:
        if not pipe_name or not pipe_name.strip():
            raise ValueError("pipe_name must be a non-empty random identifier")
        if session_secret is not None and len(session_secret) == 0:
            raise ValueError("session_secret must not be empty")
        self.pipe_name = pipe_name.strip()
        self.full_pipe_path = f"\\\\.\\pipe\\{self.pipe_name}"
        self._session_secret = (
            session_secret if session_secret is not None else secrets.token_bytes(32)
        )
        self._client_sid = client_sid
        self._client_pid = client_pid
        self._parent_pid = parent_pid
        self._idle_timeout_sec = idle_timeout_sec
        self._allow_unverified_client = allow_unverified_client
        self._enumerator_factory = enumerator_factory or WindowsDeviceEnumerator
        self._device_opener = device_opener or (
            lambda d: WindowsRawDeviceReader(
                device_path=d.device_path,
                physical_disk_number=d.physical_disk_number,
            )
        )
        self._resolver_factory = resolver_factory or WindowsVolumeIdentityResolver

        self._devices_lock = threading.Lock()
        self._active_devices: dict[str, ReadOnlyBlockDevice] = {}
        self._is_running = True
        self._authenticated = False
        self._last_activity = time.monotonic()

    def process_request(self, req: HelperRequest) -> HelperResponse:
        """Dispatch a single request with strict authentication, identity, and bounds validation."""
        self._last_activity = time.monotonic()
        cmd = req.command.upper()

        if cmd == "AUTH":
            if hmac.compare_digest(req.auth_secret, self._session_secret):
                self._authenticated = True
                return HelperResponse(success=True)
            self._authenticated = False
            return HelperResponse(
                success=False, error="Authentication failed: invalid session secret"
            )

        if not self._authenticated:
            return HelperResponse(
                success=False, error="Unauthenticated request rejected; AUTH required first"
            )

        if cmd == "PING":
            return HelperResponse(success=True)

        if cmd == "OPEN":
            return self._handle_open(req)

        if cmd == "READ":
            return self._handle_read(req)

        if cmd == "CANCEL":
            return self._handle_cancel(req)

        if cmd == "CLOSE":
            return self._handle_close(req)

        if cmd == "EXIT":
            self.shutdown()
            return HelperResponse(success=True)

        return HelperResponse(success=False, error=f"Unknown command: {cmd}")

    def _handle_open(self, req: HelperRequest) -> HelperResponse:
        """Open raw device STRICTLY by re-enumerating and validating hardware identity."""
        if req.disk_number < 0:
            return HelperResponse(success=False, error="Invalid negative physical disk number")

        try:
            enumerator = self._enumerator_factory()
            discovered_list = enumerator.enumerate_devices()
            matched = next(
                (d for d in discovered_list if d.physical_disk_number == req.disk_number), None
            )
            if matched is None:
                return HelperResponse(
                    success=False,
                    error=f"PhysicalDrive{req.disk_number} not found during helper re-enumeration",
                )

            resolver = self._resolver_factory()
            resolver.validate_source_disk_safety(
                disk_number=matched.physical_disk_number,
                is_removable=matched.is_removable,
                allow_fixed=req.allow_fixed,
            )

            reader = self._device_opener(matched)
            if not _identity_matches_request(matched, reader, req):
                with contextlib.suppress(Exception):
                    reader.close()
                return HelperResponse(
                    success=False,
                    error=(
                        f"Device identity mismatch opening PhysicalDrive{req.disk_number}; "
                        "refusing handle."
                    ),
                )

            handle_id = f"h_{uuid.uuid4().hex[:12]}"
            with self._devices_lock:
                self._active_devices[handle_id] = reader

            id_rec = reader.identity
            dev_info = reader.device_info
            return HelperResponse(
                success=True,
                handle_id=handle_id,
                size_bytes=reader.size_bytes,
                sector_size=reader.logical_sector_size,
                vendor=id_rec.vendor,
                product=id_rec.product,
                serial=id_rec.serial,
                sector0_hash=id_rec.sector0_hash,
                bus_type=dev_info.bus_type or "Unknown",
                is_removable=dev_info.is_removable,
            )
        except Exception as exc:
            logger.exception("Failed to open disk %d in helper: %s", req.disk_number, exc)
            return HelperResponse(success=False, error=str(exc))

    def _handle_read(self, req: HelperRequest) -> HelperResponse:
        """Validate strict bounds and 1 MiB cap, then read raw bytes from block device."""
        with self._devices_lock:
            reader = self._active_devices.get(req.handle_id)
        if not reader:
            return HelperResponse(success=False, error=f"Invalid or closed handle: {req.handle_id}")

        if req.offset < 0 or req.length < 0:
            return HelperResponse(
                success=False,
                error=f"Invalid bounds: offset={req.offset}, length={req.length}",
            )

        if req.length > MAX_HELPER_READ_BYTES:
            return HelperResponse(
                success=False,
                error=(
                    f"Read length {req.length} exceeds MAX_HELPER_READ_BYTES "
                    f"({MAX_HELPER_READ_BYTES})"
                ),
            )

        try:
            reader.validate_bounds(req.offset, req.length)
            raw_data = reader.read_at(req.offset, req.length)
            return HelperResponse(success=True, handle_id=req.handle_id, data=raw_data)
        except (DeviceClosedError, DeviceOutOfBoundsError) as exc:
            return HelperResponse(success=False, handle_id=req.handle_id, error=str(exc))
        except Exception as exc:
            logger.exception("Read error on handle %s: %s", req.handle_id, exc)
            return HelperResponse(success=False, handle_id=req.handle_id, error=str(exc))

    def _handle_cancel(self, req: HelperRequest) -> HelperResponse:
        """Cancel hung I/O on device."""
        with self._devices_lock:
            reader = self._active_devices.get(req.handle_id)
        if reader and hasattr(reader, "cancel"):
            reader.cancel()
        return HelperResponse(success=True, handle_id=req.handle_id)

    def _handle_close(self, req: HelperRequest) -> HelperResponse:
        """Close device and release Win32 handle."""
        with self._devices_lock:
            reader = self._active_devices.pop(req.handle_id, None)
        if reader:
            with contextlib.suppress(Exception):
                reader.close()
        return HelperResponse(success=True, handle_id=req.handle_id)

    def shutdown(self) -> None:
        """Cancel pending I/O, close all open handles, and mark service stopped."""
        self._is_running = False
        with self._devices_lock:
            devices = list(self._active_devices.values())
            self._active_devices.clear()
        for dev in devices:
            if hasattr(dev, "cancel"):
                with contextlib.suppress(Exception):
                    dev.cancel()
            with contextlib.suppress(Exception):
                dev.close()

    def _verify_connected_client(self, pipe_handle: Any) -> bool:
        """Verify connected client's PID and SID before reading any request."""
        if os.name != "nt":
            return True
        if self._allow_unverified_client and self._client_pid is None and self._client_sid is None:
            return True
        if not self._allow_unverified_client and (
            not self._client_sid or not self._client_sid.startswith("S-1-")
        ):
            logger.warning("Refusing pipe client: missing or invalid expected client_sid")
            return False
        client_pid_val = wintypes.DWORD(0)
        if not _kernel32.GetNamedPipeClientProcessId(pipe_handle, ctypes.byref(client_pid_val)):
            logger.warning("Failed to resolve GetNamedPipeClientProcessId")
            return False
        pid = int(client_pid_val.value)
        if self._client_pid is not None and pid != self._client_pid:
            logger.warning(
                "Rejected pipe client PID mismatch: expected %d, got %d", self._client_pid, pid
            )
            return False
        if self._client_sid is not None:
            actual_sid = _query_process_sid(pid)
            if actual_sid != self._client_sid:
                logger.warning(
                    "Rejected pipe client SID mismatch: expected %s, got %s",
                    self._client_sid,
                    actual_sid,
                )
                return False
        return True

    def _start_lifecycle_watchdog(self, pipe_handle: Any) -> threading.Thread:
        """Monitor parent process exit and idle timeout to prevent orphaned elevated handles."""

        def _watch() -> None:
            parent_handle = None
            if os.name == "nt" and self._parent_pid and self._parent_pid > 0:
                parent_handle = _kernel32.OpenProcess(
                    0x00100000,
                    False,
                    wintypes.DWORD(self._parent_pid),  # SYNCHRONIZE
                )
            try:
                while self._is_running:
                    if parent_handle:
                        wait_rc = _kernel32.WaitForSingleObject(parent_handle, 500)
                        if wait_rc == 0:  # WAIT_OBJECT_0 -> parent exited
                            logger.info(
                                "Parent process %d exited; shutting down helper.", self._parent_pid
                            )
                            break
                    else:
                        time.sleep(0.5)

                    if time.monotonic() - self._last_activity > self._idle_timeout_sec:
                        logger.info("Helper idle timeout elapsed; shutting down.")
                        break
            finally:
                if parent_handle:
                    _kernel32.CloseHandle(parent_handle)
                if self._is_running:
                    self.shutdown()
                    with contextlib.suppress(Exception):
                        if os.name == "nt" and pipe_handle not in (0, INVALID_HANDLE_VALUE, -1):
                            _kernel32.CancelIoEx(pipe_handle, None)

        t = threading.Thread(target=_watch, daemon=True, name="helper-lifecycle-watchdog")
        t.start()
        return t

    def run_server(self) -> None:
        """Main single-client server loop listening on a private Win32 named pipe."""
        if sys.platform != "win32":
            logger.error("ElevatedReadHelperService requires Windows platform.")
            return
        if not self._allow_unverified_client and (
            not self._client_sid or not self._client_sid.startswith("S-1-")
        ):
            raise ValueError(
                "ElevatedReadHelperService requires a valid client_sid unless "
                "allow_unverified_client=True"
            )

        kernel32 = _kernel32
        pipe_buffer_size = MAX_HELPER_READ_BYTES + 4096
        sec_attrs, sd_ptr = _build_restricted_security_attributes(self._client_sid)
        try:
            pipe_handle = kernel32.CreateNamedPipeW(
                self.full_pipe_path,
                PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1,  # Single client instance only
                pipe_buffer_size,
                pipe_buffer_size,
                NMPWAIT_USE_DEFAULT_WAIT,
                ctypes.byref(sec_attrs) if sec_attrs is not None else None,
            )
        finally:
            if sd_ptr is not None:
                kernel32.LocalFree(sd_ptr)

        if pipe_handle in (0, INVALID_HANDLE_VALUE, -1):
            logger.error("CreateNamedPipe failed on %s", self.full_pipe_path)
            return

        self._start_lifecycle_watchdog(pipe_handle)

        try:
            connected = kernel32.ConnectNamedPipe(pipe_handle, None)
            if not connected:
                err = ctypes.get_last_error()
                if err != 535:  # ERROR_PIPE_CONNECTED
                    return

            if not self._verify_connected_client(pipe_handle):
                return

            self._handle_client_connection(pipe_handle)
        finally:
            with contextlib.suppress(Exception):
                kernel32.DisconnectNamedPipe(pipe_handle)
                kernel32.CloseHandle(pipe_handle)
            self.shutdown()

    def _handle_client_connection(self, pipe_handle: Any) -> None:
        """Process length-prefixed binary frames from the authenticated client."""
        while self._is_running:
            req_frame = _read_framed_pipe(pipe_handle)
            if req_frame is None:
                break

            try:
                req = HelperRequest.deserialize(req_frame)
                resp = self.process_request(req)
                resp_bytes = resp.serialize()
                if not _write_framed_pipe(pipe_handle, resp_bytes):
                    break
                if req.command.upper() == "AUTH" and not resp.success:
                    break
                if req.command.upper() == "EXIT":
                    break
            except Exception as exc:
                logger.exception("Malformed binary frame on helper pipe: %s", exc)
                err_resp = HelperResponse(success=False, error=f"Malformed request: {exc}")
                with contextlib.suppress(Exception):
                    _write_framed_pipe(pipe_handle, err_resp.serialize())
                break


def main(argv: list[str] | None = None) -> None:
    """Entry point when executed as a standalone elevated helper process."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [ElevatedHelper] %(message)s",
    )
    parser = argparse.ArgumentParser(description="RecoverX elevated read helper")
    parser.add_argument("--pipe-name", required=True, help="Random per-session pipe name")
    parser.add_argument("--client-sid", default=None, help="GUI user SID")
    parser.add_argument("--client-pid", type=int, default=None, help="GUI parent PID")
    parser.add_argument("--secret-file", required=True, help="Path to temporary secret file")
    args = parser.parse_args(argv)

    secret_path = Path(args.secret_file)
    try:
        secret_hex = secret_path.read_text(encoding="utf-8").strip()
        session_secret = bytes.fromhex(secret_hex)
    finally:
        with contextlib.suppress(OSError):
            secret_path.unlink()

    if not session_secret:
        raise ValueError("Elevated helper session_secret must not be empty")
    if os.name == "nt" and (not args.client_sid or not args.client_sid.startswith("S-1-")):
        raise ValueError("Elevated helper requires a valid --client-sid on Windows")

    service = ElevatedReadHelperService(
        pipe_name=args.pipe_name,
        session_secret=session_secret,
        client_sid=args.client_sid,
        client_pid=args.client_pid,
        parent_pid=args.client_pid,
    )
    logger.info("Starting hardened elevated read helper on pipe: %s", args.pipe_name)
    service.run_server()


if __name__ == "__main__":
    main()
