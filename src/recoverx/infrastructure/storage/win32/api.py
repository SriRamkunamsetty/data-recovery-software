"""Audited Win32 ctypes function bindings and error mapping for Windows storage."""

import ctypes
import re
import sys
from ctypes import wintypes
from typing import Any

from recoverx.infrastructure.storage.base import (
    DeviceAccessDeniedError,
    DeviceClosedError,
    DeviceHangError,
    DeviceReadError,
    DeviceRemovedError,
    DeviceSharingViolationError,
    StorageError,
)
from recoverx.infrastructure.storage.win32.constants import (
    ERROR_ACCESS_DENIED,
    ERROR_DEVICE_NOT_CONNECTED,
    ERROR_INVALID_HANDLE,
    ERROR_MORE_DATA,
    ERROR_NOT_READY,
    ERROR_OPERATION_ABORTED,
    ERROR_SHARING_VIOLATION,
    FILE_SHARE_READ,
    FILE_SHARE_WRITE,
    GENERIC_READ,
    INVALID_HANDLE_VALUE,
    IOCTL_DISK_GET_DRIVE_GEOMETRY,
    IOCTL_DISK_GET_DRIVE_GEOMETRY_EX,
    IOCTL_DISK_GET_LENGTH_INFO,
    IOCTL_STORAGE_GET_DEVICE_NUMBER,
    IOCTL_STORAGE_QUERY_PROPERTY,
    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
    OPEN_EXISTING,
    VOLUME_DISK_EXTENTS,
    make_volume_disk_extents_type,
)

IOCTL_DISK_GET_DRIVE_LAYOUT_EX = 0x00070050

# Runtime Win32 allowlist (CLAUDE.md Rule 9 & docs/WIN32_ALLOWLIST.md)
ALLOWED_IOCTL_CODES: frozenset[int] = frozenset(
    {
        IOCTL_DISK_GET_DRIVE_GEOMETRY,
        IOCTL_DISK_GET_DRIVE_GEOMETRY_EX,
        IOCTL_DISK_GET_LENGTH_INFO,
        IOCTL_DISK_GET_DRIVE_LAYOUT_EX,
        IOCTL_STORAGE_GET_DEVICE_NUMBER,
        IOCTL_STORAGE_QUERY_PROPERTY,
        IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
    }
)
APPROVED_SHARE_MODES: frozenset[int] = frozenset(
    {
        0,
        FILE_SHARE_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
    }
)
_ALLOWED_DEVICE_PATH_RE = re.compile(r"^\\\\\.\\(PhysicalDrive\d+|[A-Za-z]:)$")

# On Windows, load kernel32.dll with strict signatures.
# On non-Windows platforms (e.g., Linux CI), keep references None or mockable.
_IS_WINDOWS = sys.platform == "win32"
_kernel32: Any = None

if _IS_WINDOWS:
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # CreateFileW
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,  # lpFileName
        wintypes.DWORD,  # dwDesiredAccess
        wintypes.DWORD,  # dwShareMode
        ctypes.c_void_p,  # lpSecurityAttributes
        wintypes.DWORD,  # dwCreationDisposition
        wintypes.DWORD,  # dwFlagsAndAttributes
        wintypes.HANDLE,  # hTemplateFile
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE

    # CloseHandle
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    # ReadFile
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,  # hFile
        ctypes.c_void_p,  # lpBuffer
        wintypes.DWORD,  # nNumberOfBytesToRead
        ctypes.POINTER(wintypes.DWORD),  # lpNumberOfBytesRead
        ctypes.c_void_p,  # lpOverlapped
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL

    # DeviceIoControl
    _kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE,  # hDevice
        wintypes.DWORD,  # dwIoControlCode
        ctypes.c_void_p,  # lpInBuffer
        wintypes.DWORD,  # nInBufferSize
        ctypes.c_void_p,  # lpOutBuffer
        wintypes.DWORD,  # nOutBufferSize
        ctypes.POINTER(wintypes.DWORD),  # lpBytesReturned
        ctypes.c_void_p,  # lpOverlapped
    ]
    _kernel32.DeviceIoControl.restype = wintypes.BOOL

    # CancelIoEx
    _kernel32.CancelIoEx.argtypes = [
        wintypes.HANDLE,  # hFile
        ctypes.c_void_p,  # lpOverlapped
    ]
    _kernel32.CancelIoEx.restype = wintypes.BOOL

    # SetFilePointerEx
    _kernel32.SetFilePointerEx.argtypes = [
        wintypes.HANDLE,  # hFile
        ctypes.c_int64,  # liDistanceToMove
        ctypes.POINTER(ctypes.c_int64),  # lpNewFilePointer
        wintypes.DWORD,  # dwMoveMethod
    ]
    _kernel32.SetFilePointerEx.restype = wintypes.BOOL

    # Named pipe APIs
    _kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,  # lpName
        wintypes.DWORD,  # dwOpenMode
        wintypes.DWORD,  # dwPipeMode
        wintypes.DWORD,  # nMaxInstances
        wintypes.DWORD,  # nOutBufferSize
        wintypes.DWORD,  # nInBufferSize
        wintypes.DWORD,  # nDefaultTimeOut
        ctypes.c_void_p,  # lpSecurityAttributes
    ]
    _kernel32.CreateNamedPipeW.restype = wintypes.HANDLE

    _kernel32.ConnectNamedPipe.argtypes = [
        wintypes.HANDLE,  # hNamedPipe
        ctypes.c_void_p,  # lpOverlapped
    ]
    _kernel32.ConnectNamedPipe.restype = wintypes.BOOL

    _kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    _kernel32.DisconnectNamedPipe.restype = wintypes.BOOL

    _kernel32.WaitNamedPipeW.argtypes = [
        wintypes.LPCWSTR,  # lpNamedPipeName
        wintypes.DWORD,  # nTimeOut
    ]
    _kernel32.WaitNamedPipeW.restype = wintypes.BOOL

    # Volume & directory information APIs
    _kernel32.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR,  # lpRootPathName
        wintypes.LPWSTR,  # lpVolumeNameBuffer
        wintypes.DWORD,  # nVolumeNameSize
        ctypes.POINTER(wintypes.DWORD),  # lpVolumeSerialNumber
        ctypes.POINTER(wintypes.DWORD),  # lpMaximumComponentLength
        ctypes.POINTER(wintypes.DWORD),  # lpFileSystemFlags
        wintypes.LPWSTR,  # lpFileSystemNameBuffer
        wintypes.DWORD,  # nFileSystemNameSize
    ]
    _kernel32.GetVolumeInformationW.restype = wintypes.BOOL

    _kernel32.GetWindowsDirectoryW.argtypes = [
        wintypes.LPWSTR,  # lpBuffer
        wintypes.UINT,  # uSize
    ]
    _kernel32.GetWindowsDirectoryW.restype = wintypes.UINT

    _kernel32.GetSystemDirectoryW.argtypes = [
        wintypes.LPWSTR,  # lpBuffer
        wintypes.UINT,  # uSize
    ]
    _kernel32.GetSystemDirectoryW.restype = wintypes.UINT

    # Process & synchronization APIs for elevated helper lifecycle
    _kernel32.WaitForSingleObject.argtypes = [
        wintypes.HANDLE,  # hHandle
        wintypes.DWORD,  # dwMilliseconds
    ]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD

    _kernel32.TerminateProcess.argtypes = [
        wintypes.HANDLE,  # hProcess
        wintypes.UINT,  # uExitCode
    ]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    _kernel32.GetNamedPipeClientProcessId.argtypes = [
        wintypes.HANDLE,  # Pipe
        ctypes.POINTER(wintypes.ULONG),  # ClientProcessId
    ]
    _kernel32.GetNamedPipeClientProcessId.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [
        wintypes.DWORD,  # dwDesiredAccess
        wintypes.BOOL,  # bInheritHandle
        wintypes.DWORD,  # dwProcessId
    ]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def map_win32_error(error_code: int, target_description: str) -> StorageError:
    """Translate Win32 error codes into specific, actionable domain StorageErrors."""
    msg = f"Win32 error {error_code} on {target_description}"
    err: StorageError
    if error_code == ERROR_ACCESS_DENIED:
        err = DeviceAccessDeniedError(
            f"Access denied ({msg}). Reading physical disk devices requires administrative "
            f"privileges. Please run RecoverX elevated or use the elevated read helper."
        )
    elif error_code == ERROR_SHARING_VIOLATION:
        err = DeviceSharingViolationError(
            f"Sharing violation ({msg}). Another process, system service, or volume lock "
            "has exclusive access to this device. Close competing applications or dismount volumes."
        )
    elif error_code in (ERROR_DEVICE_NOT_CONNECTED, ERROR_NOT_READY):
        err = DeviceRemovedError(
            f"Device removed or unreachable ({msg}). Removable media was disconnected during I/O."
        )
    elif error_code == ERROR_INVALID_HANDLE:
        err = DeviceClosedError(f"Invalid handle ({msg}). Storage device handle is closed.")
    elif error_code == ERROR_OPERATION_ABORTED:
        err = DeviceHangError(
            f"Operation aborted ({msg}). The I/O request was cancelled or timed out."
        )
    else:
        err = DeviceReadError(f"I/O error ({msg}). Win32 system error code: {error_code}.")
    err.win32_error_code = error_code
    return err


def win32_create_file(
    path: str,
    desired_access: int,
    share_mode: int,
    creation_disposition: int,
    flags_and_attributes: int,
) -> int:
    """Wrapper around CreateFileW enforcing read-only allowlist (CLAUDE.md Rules 1 & 9)."""
    if desired_access != GENERIC_READ:
        raise ValueError(
            f"FATAL SAFETY VIOLATION: CreateFile desired_access=0x{desired_access:08X} "
            "rejected; only exact GENERIC_READ is allowlisted!"
        )
    if creation_disposition != OPEN_EXISTING:
        raise ValueError(
            f"FATAL SAFETY VIOLATION: CreateFile disposition={creation_disposition} "
            "rejected; only OPEN_EXISTING is allowlisted!"
        )
    if share_mode not in APPROVED_SHARE_MODES:
        raise ValueError(
            f"FATAL SAFETY VIOLATION: CreateFile share_mode=0x{share_mode:08X} rejected!"
        )
    if not _ALLOWED_DEVICE_PATH_RE.match(path):
        raise ValueError(
            f"FATAL SAFETY VIOLATION: CreateFile path '{path}' rejected; "
            "must match \\\\.\\PhysicalDrive<N> or \\\\.\\<letter>:"
        )

    if not _IS_WINDOWS or _kernel32 is None:
        raise OSError("Win32 storage APIs are only supported on Windows hosts.")

    handle = _kernel32.CreateFileW(
        path,
        desired_access,
        share_mode,
        None,
        creation_disposition,
        flags_and_attributes,
        None,
    )

    if handle is None:
        handle_val = 0
    elif isinstance(handle, int):
        handle_val = handle
    else:
        raw_val = getattr(handle, "value", None)
        handle_val = int(raw_val) if raw_val is not None else 0

    if handle_val in (0, -1, INVALID_HANDLE_VALUE):
        err = ctypes.get_last_error()
        raise map_win32_error(err, path)

    return handle_val


def win32_close_handle(handle: int) -> None:
    """Close Win32 file or device handle."""
    if _IS_WINDOWS and _kernel32 is not None and handle not in (0, -1, INVALID_HANDLE_VALUE):
        _kernel32.CloseHandle(wintypes.HANDLE(handle))


def win32_device_io_control(
    handle: int,
    io_control_code: int,
    in_buffer: Any | None = None,
    out_buffer: Any | None = None,
) -> int:
    """Send an allowlisted DeviceIoControl command to a Win32 device handle."""
    if io_control_code not in ALLOWED_IOCTL_CODES:
        raise ValueError(
            f"FATAL SAFETY VIOLATION: IOCTL 0x{io_control_code:08X} "
            "is not on docs/WIN32_ALLOWLIST.md!"
        )

    if not _IS_WINDOWS or _kernel32 is None:
        raise OSError("Win32 storage APIs are only supported on Windows hosts.")

    in_buf_ptr = ctypes.byref(in_buffer) if in_buffer is not None else None
    in_buf_size = ctypes.sizeof(in_buffer) if in_buffer is not None else 0

    out_buf_ptr = ctypes.byref(out_buffer) if out_buffer is not None else None
    out_buf_size = ctypes.sizeof(out_buffer) if out_buffer is not None else 0

    bytes_returned = wintypes.DWORD(0)

    success = _kernel32.DeviceIoControl(
        wintypes.HANDLE(handle),
        io_control_code,
        in_buf_ptr,
        in_buf_size,
        out_buf_ptr,
        out_buf_size,
        ctypes.pointer(bytes_returned),
        None,
    )

    if not success:
        err = ctypes.get_last_error()
        raise map_win32_error(err, f"IOCTL 0x{io_control_code:08X}")

    return int(bytes_returned.value)


def win32_read_file(handle: int, length: int) -> bytes:
    """Read bytes from Win32 device handle into memory buffer."""
    if not _IS_WINDOWS or _kernel32 is None:
        raise OSError("Win32 storage APIs are only supported on Windows hosts.")

    buf = ctypes.create_string_buffer(length)
    bytes_read = wintypes.DWORD(0)

    success = _kernel32.ReadFile(
        wintypes.HANDLE(handle),
        buf,
        length,
        ctypes.pointer(bytes_read),
        None,
    )

    if not success:
        err = ctypes.get_last_error()
        raise map_win32_error(err, f"ReadFile ({length} bytes)")

    return buf.raw[: bytes_read.value]


def win32_seek(handle: int, offset: int) -> int:
    """Seek to a 64-bit byte offset on a block device."""
    if not _IS_WINDOWS or _kernel32 is None:
        raise OSError("Win32 storage APIs are only supported on Windows hosts.")

    new_pos = ctypes.c_int64(0)
    file_begin = 0
    success = _kernel32.SetFilePointerEx(
        wintypes.HANDLE(handle),
        ctypes.c_int64(offset),
        ctypes.pointer(new_pos),
        file_begin,
    )
    if not success:
        err = ctypes.get_last_error()
        raise map_win32_error(err, f"SetFilePointerEx(0x{offset:X})")

    return int(new_pos.value)


def win32_cancel_io(handle: int) -> bool:
    """Cancel pending asynchronous or hung I/O requests on a handle."""
    if not _IS_WINDOWS or _kernel32 is None:
        return False

    success = _kernel32.CancelIoEx(wintypes.HANDLE(handle), None)
    return bool(success)


def win32_get_volume_disk_extents(handle: int) -> tuple[int, ...]:
    """Query IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, expanding buffer on ERROR_MORE_DATA."""
    extents: Any = VOLUME_DISK_EXTENTS()
    try:
        win32_device_io_control(
            handle,
            IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
            out_buffer=extents,
        )
    except DeviceReadError as exc:
        if getattr(exc, "win32_error_code", None) != ERROR_MORE_DATA:
            raise
        needed = int(getattr(extents, "NumberOfDiskExtents", 0))
        if needed <= 8:
            needed = 64
        needed = min(needed, 1024)
        extents = make_volume_disk_extents_type(needed)()
        win32_device_io_control(
            handle,
            IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
            out_buffer=extents,
        )

    count = int(extents.NumberOfDiskExtents)
    max_slots = len(extents.Extents)
    disk_nums: list[int] = []
    seen: set[int] = set()
    for idx in range(min(count, max_slots)):
        disk_num = int(extents.Extents[idx].DiskNumber)
        if disk_num not in seen:
            seen.add(disk_num)
            disk_nums.append(disk_num)
    return tuple(disk_nums)


def win32_get_volume_information(root_path: str) -> tuple[str, str]:
    """Return (volume_serial_id, filesystem_name) using configured GetVolumeInformationW."""
    if not _IS_WINDOWS or _kernel32 is None:
        return "", ""
    serial_num = wintypes.DWORD(0)
    fs_buf = ctypes.create_unicode_buffer(260)
    success = _kernel32.GetVolumeInformationW(
        root_path,
        None,
        0,
        ctypes.byref(serial_num),
        None,
        None,
        fs_buf,
        len(fs_buf),
    )
    if not success:
        return "", ""
    return f"VOL-SERIAL-{serial_num.value:08X}", fs_buf.value


def win32_get_windows_directory() -> str:
    """Return Windows directory path using configured GetWindowsDirectoryW."""
    if not _IS_WINDOWS or _kernel32 is None:
        return ""
    buf = ctypes.create_unicode_buffer(260)
    length = int(_kernel32.GetWindowsDirectoryW(buf, len(buf)))
    if length <= 0:
        return ""
    if length > len(buf):
        buf = ctypes.create_unicode_buffer(length)
        if int(_kernel32.GetWindowsDirectoryW(buf, len(buf))) <= 0:
            return ""
    return buf.value


def win32_get_system_directory() -> str:
    """Return Windows System32 directory path using configured GetSystemDirectoryW."""
    if not _IS_WINDOWS or _kernel32 is None:
        return ""
    buf = ctypes.create_unicode_buffer(260)
    length = int(_kernel32.GetSystemDirectoryW(buf, len(buf)))
    if length <= 0:
        return ""
    if length > len(buf):
        buf = ctypes.create_unicode_buffer(length)
        if int(_kernel32.GetSystemDirectoryW(buf, len(buf))) <= 0:
            return ""
    return buf.value
