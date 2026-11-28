"""Named pipe client and proxy device reader communicating with Elevated Helper v2 (M17-M18)."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import logging
import os
import secrets
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from ctypes import wintypes
from pathlib import Path
from typing import Any

from recoverx.domain.device import DeviceIdentity, StorageDevice
from recoverx.domain.enums import DeviceTriageStatus
from recoverx.infrastructure.storage.base import (
    DeviceAccessDeniedError,
    DeviceClosedError,
    DeviceDisconnectedError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)
from recoverx.infrastructure.storage.win32.api import _IS_WINDOWS, _kernel32
from recoverx.infrastructure.storage.win32.constants import (
    FILE_ATTRIBUTE_NORMAL,
    GENERIC_READ,
    GENERIC_WRITE,
    INVALID_HANDLE_VALUE,
    OPEN_EXISTING,
    SECURITY_ANONYMOUS,
    SECURITY_SQOS_PRESENT,
)
from recoverx.infrastructure.storage.win32.helper.protocol import (
    MAX_HELPER_READ_BYTES,
    HelperRequest,
    HelperResponse,
)

logger = logging.getLogger(__name__)


class NamedPipeClient:
    """IPC client communicating with ElevatedReadHelperService over a local named pipe."""

    def __init__(
        self,
        pipe_name: str,
        session_secret: bytes = b"",
        dispatcher: Callable[[HelperRequest], HelperResponse] | None = None,
        *,
        allow_empty_secret: bool = False,
    ) -> None:
        if not pipe_name or not pipe_name.strip():
            raise ValueError("pipe_name must not be empty")
        if not session_secret and not allow_empty_secret:
            raise ValueError("session_secret must not be empty")
        self.pipe_name = pipe_name.strip()
        self.full_pipe_path = f"\\\\.\\pipe\\{self.pipe_name}"
        self._session_secret = session_secret
        self._dispatcher = dispatcher
        self._pipe_handle: Any = INVALID_HANDLE_VALUE
        self._is_connected = False
        self._in_flight_lock = threading.Lock()
        self._in_flight_count = 0

    @property
    def has_in_flight_request(self) -> bool:
        """Return True if a synchronous Win32 pipe request is currently in progress."""
        with self._in_flight_lock:
            return self._in_flight_count > 0

    def cancel_io(self) -> bool:
        """Cancel pending synchronous/blocked I/O on the underlying pipe handle."""
        if (
            self._pipe_handle not in (0, INVALID_HANDLE_VALUE, -1)
            and _IS_WINDOWS
            and _kernel32 is not None
        ):
            return bool(_kernel32.CancelIoEx(wintypes.HANDLE(self._pipe_handle), None))
        return False

    def connect(self, timeout_ms: int = 5000) -> bool:
        """Connect to the named pipe service with SQOS anonymous flags and authenticate."""
        if self._dispatcher is not None:
            self._is_connected = True
            return self._send_auth()

        if not _IS_WINDOWS or _kernel32 is None:
            raise OSError("Named pipe client requires Windows platform.")

        available = _kernel32.WaitNamedPipeW(self.full_pipe_path, wintypes.DWORD(timeout_ms))
        if not available:
            logger.warning("WaitNamedPipe timed out on %s", self.full_pipe_path)
            return False

        # Security Quality of Service: prevent elevated server impersonating GUI client
        flags = FILE_ATTRIBUTE_NORMAL | SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS
        handle = _kernel32.CreateFileW(
            self.full_pipe_path,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            flags,
            None,
        )

        handle_val = handle if isinstance(handle, int) else getattr(handle, "value", -1)
        if handle_val in (0, INVALID_HANDLE_VALUE, -1):
            err = ctypes.get_last_error()
            logger.error("Failed to connect to pipe %s (error %d)", self.full_pipe_path, err)
            return False

        self._pipe_handle = handle_val
        self._is_connected = True
        if not self._send_auth():
            self.close()
            return False
        return True

    def _send_auth(self) -> bool:
        """Authenticate against the elevated helper using the per-session secret."""
        resp = self.send_request(HelperRequest(command="AUTH", auth_secret=self._session_secret))
        if not resp.success:
            logger.error("Elevated helper AUTH failed: %s", resp.error)
            return False
        return True

    def connect_with_retry(self, timeout_ms: int = 5000, poll_interval_s: float = 0.1) -> bool:
        """Poll until the elevated helper pipe becomes available or timeout elapses."""
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            if self.connect(timeout_ms=250):
                return True
            time.sleep(poll_interval_s)
        return False

    def send_request(self, req: HelperRequest) -> HelperResponse:
        """Send a framed binary request message and read the binary response."""
        if not self._is_connected:
            raise DeviceClosedError("NamedPipeClient is not connected.")

        if self._dispatcher is not None:
            # Round-trip through serialize/deserialize so wire format bugs cannot hide in tests
            raw_req = req.serialize()
            parsed_req = HelperRequest.deserialize(raw_req)
            raw_resp = self._dispatcher(parsed_req).serialize()
            return HelperResponse.deserialize(raw_resp)

        if not _IS_WINDOWS or _kernel32 is None:
            raise OSError("Named pipe client requires Windows platform.")

        from recoverx.infrastructure.storage.win32.helper.service import (
            _read_framed_pipe,
            _write_framed_pipe,
        )

        req_bytes = req.serialize()
        pipe_handle = wintypes.HANDLE(self._pipe_handle)
        with self._in_flight_lock:
            self._in_flight_count += 1
        try:
            if not _write_framed_pipe(pipe_handle, req_bytes, kernel32=_kernel32):
                err = ctypes.get_last_error()
                raise DeviceReadError(
                    f"Failed to write framed request to helper pipe (error {err})"
                )

            resp_raw = _read_framed_pipe(pipe_handle, kernel32=_kernel32)
            if resp_raw is None:
                err = ctypes.get_last_error()
                raise DeviceReadError(
                    f"Failed to read framed response from helper pipe (error {err})"
                )
        finally:
            with self._in_flight_lock:
                self._in_flight_count -= 1

        return HelperResponse.deserialize(resp_raw)

    def close(self) -> None:
        """Close connection to the pipe."""
        if self._is_connected:
            self._is_connected = False
            if self._pipe_handle not in (0, INVALID_HANDLE_VALUE, -1) and (
                _IS_WINDOWS and _kernel32 is not None
            ):
                if self.has_in_flight_request:
                    with contextlib.suppress(Exception):
                        _kernel32.CancelIoEx(wintypes.HANDLE(self._pipe_handle), None)
                _kernel32.CloseHandle(wintypes.HANDLE(self._pipe_handle))
                self._pipe_handle = INVALID_HANDLE_VALUE


class WindowsElevatedDeviceReader(ReadOnlyBlockDevice):
    """Read-only block device proxying validated-identity requests to Elevated Helper v2."""

    def __init__(
        self,
        pipe_client: NamedPipeClient,
        device_path: str,
        physical_disk_number: int | None = None,
        expected_identity: DeviceIdentity | None = None,
        allow_fixed: bool = False,
        owns_client: bool = False,
        helper_process_handle: int | None = None,
    ) -> None:
        if physical_disk_number is None or physical_disk_number < 0:
            raise DeviceAccessDeniedError(
                f"Cannot open '{device_path}': helper requires a valid physical disk number."
            )

        self.device_path = device_path
        self._pipe_client = pipe_client
        self._owns_client = owns_client
        self._disk_number = physical_disk_number
        self._helper_process_handle = helper_process_handle
        self._is_closed = True

        try:
            if not self._pipe_client._is_connected and not self._pipe_client.connect():
                raise DeviceAccessDeniedError(
                    f"Could not connect to elevated helper pipe {pipe_client.pipe_name}."
                )

            req = HelperRequest(
                command="OPEN",
                disk_number=physical_disk_number,
                expected_vendor=expected_identity.vendor if expected_identity else "",
                expected_product=expected_identity.product if expected_identity else "",
                expected_serial=expected_identity.serial if expected_identity else "",
                expected_capacity_bytes=expected_identity.capacity_bytes
                if expected_identity
                else 0,
                expected_sector0_hash=expected_identity.sector0_hash if expected_identity else "",
                allow_fixed=allow_fixed,
            )
            resp = self._pipe_client.send_request(req)
            if not resp.success:
                raise DeviceAccessDeniedError(
                    f"Elevated helper refused disk {physical_disk_number}: {resp.error}"
                )
        except Exception:
            self._release_owned_resources()
            raise

        self._handle_id = resp.handle_id
        self._size_bytes = resp.size_bytes
        self._sector_size = resp.sector_size or 512
        self._is_closed = False

        self._identity = DeviceIdentity(
            vendor=resp.vendor or "Unknown",
            product=resp.product or f"Physical Disk {physical_disk_number}",
            serial=resp.serial or "",
            capacity_bytes=self._size_bytes,
            logical_sector_size=self._sector_size,
            physical_sector_size=self._sector_size,
            disk_identifier=device_path,
            sector0_hash=resp.sector0_hash,
        )

        self._device_info = StorageDevice(
            identity=self._identity,
            bus_type=resp.bus_type or "Unknown",
            physical_disk_number=self._disk_number,
            drive_letters=(),
            is_removable=resp.is_removable,
            is_read_only=True,
            triage_status=DeviceTriageStatus.UNKNOWN,
            source_path=device_path,
        )

    @property
    def identity(self) -> DeviceIdentity:
        return self._identity

    @property
    def device_info(self) -> StorageDevice:
        return self._device_info

    @property
    def size_bytes(self) -> int:
        return self._size_bytes

    @property
    def logical_sector_size(self) -> int:
        return self._sector_size

    @property
    def is_closed(self) -> bool:
        return self._is_closed

    def read_at(self, offset: int, length: int) -> bytes:
        """Proxy read request to elevated helper, splitting requests > MAX_HELPER_READ_BYTES."""
        self.validate_bounds(offset, length)
        if length == 0:
            return b""

        chunks: list[bytes] = []
        remaining = length
        curr = offset
        while remaining > 0:
            chunk_len = min(remaining, MAX_HELPER_READ_BYTES)
            req = HelperRequest(
                command="READ",
                handle_id=self._handle_id,
                offset=curr,
                length=chunk_len,
            )
            resp = self._pipe_client.send_request(req)
            if not resp.success:
                raise DeviceReadError(
                    f"Elevated read error on {self.device_path} at 0x{curr:X} "
                    f"({chunk_len} bytes): {resp.error}"
                )
            data = resp.get_data_bytes()
            if len(data) != chunk_len:
                raise DeviceReadError(
                    f"Short read via elevated helper on {self.device_path} at 0x{curr:X}: "
                    f"requested {chunk_len} bytes, got {len(data)} bytes"
                )
            chunks.append(data)
            curr += len(data)
            remaining -= len(data)

        return b"".join(chunks)

    def cancel(self, on_waiting_release: Callable[[str], None] | None = None) -> bool:
        """Cancel ongoing I/O cleanly even if a synchronous READ is blocking the pipe."""
        if self._is_closed:
            return False

        cancelled = False
        has_dispatcher = getattr(self._pipe_client, "_dispatcher", None) is not None
        in_flight = getattr(self._pipe_client, "has_in_flight_request", False) is True

        if has_dispatcher:
            try:
                resp = self._pipe_client.send_request(
                    HelperRequest(command="CANCEL", handle_id=self._handle_id)
                )
                cancelled = resp.success
            except Exception as exc:
                logger.warning("CANCEL IPC failed (%s); terminating helper", exc)
        elif in_flight:
            logger.warning("Synchronous READ in progress; aborting pipe and terminating helper")
            cancelled = self._pipe_client.cancel_io()
        else:
            cancel_done = threading.Event()
            cancel_ok = [False]

            def _send_cancel() -> None:
                try:
                    resp = self._pipe_client.send_request(
                        HelperRequest(command="CANCEL", handle_id=self._handle_id)
                    )
                    cancel_ok[0] = resp.success
                except Exception as exc:
                    logger.warning("CANCEL IPC timed out or failed (%s); terminating helper", exc)
                finally:
                    cancel_done.set()

            cancel_thread = threading.Thread(target=_send_cancel, daemon=True, name="pipe-cancel")
            cancel_thread.start()
            if cancel_done.wait(timeout=0.5):
                cancelled = cancel_ok[0]
            else:
                logger.warning("CANCEL IPC timed out; aborting pipe and terminating helper")
                self._pipe_client.cancel_io()

        if (
            self._helper_process_handle not in (None, 0, -1, INVALID_HANDLE_VALUE)
            and _IS_WINDOWS
            and _kernel32 is not None
        ):
            proc_handle = wintypes.HANDLE(self._helper_process_handle)
            wait_rc = _kernel32.WaitForSingleObject(proc_handle, 250)
            if wait_rc != 0:
                if on_waiting_release is not None:
                    on_waiting_release("Waiting for Windows to release the device")
                _kernel32.TerminateProcess(proc_handle, 1)
                cancelled = True

        if not has_dispatcher:
            self._pipe_client.close()
        return cancelled

    def revalidate_identity(self) -> None:
        """Revalidate device identity to detect disconnection."""
        if self._is_closed:
            raise DeviceClosedError(f"Cannot revalidate closed device {self.device_path}")
        if not self._identity.sector0_hash:
            raise DeviceDisconnectedError(
                f"Cannot revalidate {self.device_path}: initial sector 0 fingerprint is missing."
            )
        if self._size_bytes < self._sector_size:
            raise DeviceDisconnectedError(
                f"Cannot revalidate {self.device_path}: device smaller than one sector."
            )

        sec0 = self.read_at(0, self._sector_size)
        current_hash = hashlib.sha256(sec0).hexdigest()
        if current_hash != self._identity.sector0_hash:
            raise DeviceDisconnectedError(
                f"Device identity mismatch on {self.device_path}! "
                "Medium may have been swapped or removed."
            )

    def _release_owned_resources(self) -> None:
        """Close owned pipe client and helper process handle if initialization fails."""
        if self._owns_client:
            with contextlib.suppress(Exception):
                self._pipe_client.close()
        if (
            self._helper_process_handle not in (None, 0, -1, INVALID_HANDLE_VALUE)
            and _IS_WINDOWS
            and _kernel32 is not None
        ):
            _kernel32.CloseHandle(wintypes.HANDLE(self._helper_process_handle))
            self._helper_process_handle = None

    def close(self) -> None:
        """Close remote handle, request helper EXIT when owned, and release client."""
        if not self._is_closed:
            self._is_closed = True
            in_flight = getattr(self._pipe_client, "has_in_flight_request", False) is True
            if in_flight:
                with contextlib.suppress(Exception):
                    self._pipe_client.cancel_io()
            else:
                with contextlib.suppress(Exception):
                    self._pipe_client.send_request(
                        HelperRequest(command="CLOSE", handle_id=self._handle_id)
                    )
                if self._owns_client:
                    with contextlib.suppress(Exception):
                        self._pipe_client.send_request(HelperRequest(command="EXIT"))
            self._release_owned_resources()


def get_current_process_sid() -> str | None:
    """Return the SID string of the current GUI/CLI process user on Windows."""
    if not _IS_WINDOWS:
        return None
    from recoverx.infrastructure.storage.win32.helper.service import _query_process_sid

    return _query_process_sid(os.getpid())


def new_session_pipe_params() -> tuple[str, bytes, int, str | None]:
    """Generate a random 128-bit pipe name, 256-bit secret, client PID, and SID."""
    return (
        f"rxh2_{secrets.token_hex(16)}",
        secrets.token_bytes(32),
        os.getpid(),
        get_current_process_sid(),
    )


def launch_elevated_helper(
    pipe_name: str,
    session_secret: bytes | None = None,
    client_pid: int | None = None,
    client_sid: str | None = None,
) -> int | None:
    """Launch the helper process elevated via UAC 'runas' and return waitable process handle."""
    if not _IS_WINDOWS:
        return None

    if session_secret is not None and len(session_secret) == 0:
        raise ValueError("session_secret must not be empty")
    secret = session_secret if session_secret is not None else secrets.token_bytes(32)
    pid = client_pid or os.getpid()
    sid = client_sid or get_current_process_sid()
    if not sid or not sid.startswith("S-1-"):
        raise RuntimeError("Could not resolve current process SID for elevated helper")

    fd, secret_file_str = tempfile.mkstemp(prefix="rxh_sec_", suffix=".key")
    secret_path = Path(secret_file_str)
    launched = False
    fd_wrapped = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd_wrapped = True
            f.write(secret.hex())

        sid_flag = f" --client-sid={sid}"
        if getattr(sys, "frozen", False):
            args = (
                f"helper --pipe-name={pipe_name} --client-pid={pid}"
                f'{sid_flag} --secret-file="{secret_path}"'
            )
        else:
            args = (
                f"-m recoverx.infrastructure.storage.win32.helper.service "
                f"--pipe-name={pipe_name} --client-pid={pid}"
                f'{sid_flag} --secret-file="{secret_path}"'
            )

        class _ShellExecuteInfoW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", wintypes.ULONG),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIconOrMonitor", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        see_mask_nocloseprocess = 0x00000040
        sei = _ShellExecuteInfoW()
        sei.cbSize = ctypes.sizeof(_ShellExecuteInfoW)
        sei.fMask = see_mask_nocloseprocess
        sei.lpVerb = "runas"
        sei.lpFile = sys.executable
        sei.lpParameters = args
        sei.nShow = 0

        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_ShellExecuteInfoW)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        if not shell32.ShellExecuteExW(ctypes.byref(sei)):
            return None
        launched = True
        if not sei.hProcess:
            return None
        proc_val = (
            sei.hProcess if isinstance(sei.hProcess, int) else getattr(sei.hProcess, "value", 0)
        )
        return int(proc_val) if proc_val else None
    except Exception as exc:
        logger.error("Failed to launch elevated helper with runas: %s", exc)
        return None
    finally:
        if not fd_wrapped:
            with contextlib.suppress(OSError):
                os.close(fd)
        if not launched:
            with contextlib.suppress(OSError):
                secret_path.unlink()
