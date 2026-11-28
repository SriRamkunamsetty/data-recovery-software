"""Elevated background service providing read-only block device access over a local named pipe."""

import base64
import contextlib
import ctypes
import logging
import os
import struct
import sys
import uuid
from ctypes import wintypes
from typing import Any

from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    ReadOnlyBlockDevice,
)
from recoverx.infrastructure.storage.win32.api import _kernel32
from recoverx.infrastructure.storage.win32.constants import (
    INVALID_HANDLE_VALUE,
    NMPWAIT_USE_DEFAULT_WAIT,
    PIPE_ACCESS_DUPLEX,
    PIPE_UNLIMITED_INSTANCES,
    PIPE_WAIT,
)
from recoverx.infrastructure.storage.win32.helper.protocol import HelperRequest, HelperResponse
from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader

logger = logging.getLogger(__name__)

_MAX_PIPE_FRAME_BYTES = 16 * 1024 * 1024


class _SecurityAttributes(ctypes.Structure):
    """Win32 SECURITY_ATTRIBUTES structure."""

    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


def _build_restricted_security_attributes() -> tuple[_SecurityAttributes | None, Any]:
    """Build a SECURITY_ATTRIBUTES granting access only to Owner, Administrators, and SYSTEM."""
    if os.name != "nt" or _kernel32 is None:
        return None, None
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        sd_ptr = ctypes.c_void_p()
        # Allow Generic All for Owner (OW), Builtin Admins (BA), and Local System (SY)
        sddl = "D:(A;;GA;;;OW)(A;;GA;;;BA)(A;;GA;;;SY)"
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


class ElevatedReadHelperService:
    """Elevated worker process managing read-only raw disk handles over a secure named pipe.

    Section 3 of MASTER_PROMPT.md:
    - Runs elevated on demand.
    - Exposes only: open-by-validated-identity, read_at, metadata, close, cancel.
    - Validates every request before any I/O.
    """

    def __init__(self, pipe_name: str) -> None:
        self.pipe_name = pipe_name
        self.full_pipe_path = f"\\\\.\\pipe\\{pipe_name}"
        self._active_devices: dict[str, ReadOnlyBlockDevice] = {}
        self._is_running = True

    def process_request(self, req: HelperRequest) -> HelperResponse:
        """Dispatch a single request with strict bounds validation and error handling."""
        cmd = req.command.upper()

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
        """Open raw device in read-only mode and return identity."""
        try:
            device_path = req.device_path
            if not device_path:
                return HelperResponse(success=False, error="device_path cannot be empty")

            reader = WindowsRawDeviceReader(
                device_path=device_path,
                physical_disk_number=req.disk_number,
            )
            handle_id = f"h_{uuid.uuid4().hex[:12]}"
            self._active_devices[handle_id] = reader

            id_rec = reader.identity
            return HelperResponse(
                success=True,
                handle_id=handle_id,
                size_bytes=reader.size_bytes,
                sector_size=reader.logical_sector_size,
                vendor=id_rec.vendor,
                product=id_rec.product,
                serial=id_rec.serial,
                sector0_hash=id_rec.sector0_hash,
            )
        except Exception as exc:
            logger.exception("Failed to open device %s: %s", req.device_path, exc)
            return HelperResponse(success=False, error=str(exc))

    def _handle_read(self, req: HelperRequest) -> HelperResponse:
        """Validate bounds and read raw data from block device."""
        reader = self._active_devices.get(req.handle_id)
        if not reader:
            return HelperResponse(success=False, error=f"Invalid or closed handle: {req.handle_id}")

        if req.offset < 0 or req.length < 0:
            return HelperResponse(
                success=False,
                error=f"Invalid bounds: offset={req.offset}, length={req.length}",
            )

        try:
            reader.validate_bounds(req.offset, req.length)
            raw_data = reader.read_at(req.offset, req.length)
            b64_str = base64.b64encode(raw_data).decode("ascii")
            return HelperResponse(success=True, handle_id=req.handle_id, data_b64=b64_str)
        except (DeviceClosedError, DeviceOutOfBoundsError) as exc:
            return HelperResponse(success=False, handle_id=req.handle_id, error=str(exc))
        except Exception as exc:
            logger.exception("Read error on handle %s: %s", req.handle_id, exc)
            return HelperResponse(success=False, handle_id=req.handle_id, error=str(exc))

    def _handle_cancel(self, req: HelperRequest) -> HelperResponse:
        """Cancel hung I/O on device."""
        reader = self._active_devices.get(req.handle_id)
        if reader and hasattr(reader, "cancel"):
            reader.cancel()
        return HelperResponse(success=True, handle_id=req.handle_id)

    def _handle_close(self, req: HelperRequest) -> HelperResponse:
        """Close device and release Win32 handle."""
        reader = self._active_devices.pop(req.handle_id, None)
        if reader:
            with contextlib.suppress(Exception):
                reader.close()
        return HelperResponse(success=True, handle_id=req.handle_id)

    def shutdown(self) -> None:
        """Close all open handles and mark service stopped."""
        self._is_running = False
        for dev in list(self._active_devices.values()):
            with contextlib.suppress(Exception):
                dev.close()
        self._active_devices.clear()

    def run_server(self) -> None:
        """Main server loop listening on Win32 named pipe."""
        if sys.platform != "win32":
            logger.error("ElevatedReadHelperService requires Windows platform.")
            return

        kernel32 = _kernel32

        pipe_buffer_size = 1024 * 1024
        while self._is_running:
            sec_attrs, sd_ptr = _build_restricted_security_attributes()
            try:
                # Create pipe instance with restricted DACL and 1 MiB buffer
                pipe_handle = kernel32.CreateNamedPipeW(
                    self.full_pipe_path,
                    PIPE_ACCESS_DUPLEX,
                    PIPE_WAIT,
                    PIPE_UNLIMITED_INSTANCES,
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
                break

            try:
                # Wait for client connection
                connected = kernel32.ConnectNamedPipe(pipe_handle, None)
                if not connected:
                    err = ctypes.get_last_error()
                    # ERROR_PIPE_CONNECTED (535) means client already connected
                    if err != 535:
                        kernel32.CloseHandle(pipe_handle)
                        continue

                # Process client requests until disconnection
                self._handle_client_connection(pipe_handle)
            finally:
                kernel32.DisconnectNamedPipe(pipe_handle)
                kernel32.CloseHandle(pipe_handle)

    def _handle_client_connection(self, pipe_handle: Any) -> None:
        """Process length-prefixed framed messages from connected client."""
        while self._is_running:
            req_line = _read_framed_pipe(pipe_handle)
            if req_line is None:
                break

            try:
                req = HelperRequest.deserialize(req_line)
                resp = self.process_request(req)
                resp_bytes = resp.serialize()
                if not _write_framed_pipe(pipe_handle, resp_bytes):
                    break

                if req.command.upper() == "EXIT":
                    break
            except Exception as exc:
                logger.exception("Error processing pipe message: %s", exc)


def main() -> None:
    """Entry point when executed as a standalone elevated process."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [ElevatedHelper] %(message)s",
    )
    pipe_name = "recoverx_read_helper_default"
    for arg in sys.argv[1:]:
        if arg.startswith("--pipe-name="):
            pipe_name = arg.split("=", 1)[1]

    service = ElevatedReadHelperService(pipe_name)
    logger.info("Starting elevated read helper on pipe: %s", pipe_name)
    service.run_server()


if __name__ == "__main__":
    main()
