"""Binary wire protocol messages and serializers for Elevated Helper v2 (M17).

No JSON or base64 bulk payloads are used on the wire; every request and response
uses a strict length-prefixed binary schema and enforces MAX_HELPER_READ_BYTES.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

_FRAME_MAGIC = b"RXH2"
_PROTOCOL_VERSION = 2
MAX_HELPER_READ_BYTES = 1024 * 1024  # 1 MiB strict cap per READ call
_MAX_STRING_BYTES = 16 * 1024

_CMD_CODES: dict[str, int] = {
    "AUTH": 1,
    "PING": 2,
    "OPEN": 3,
    "READ": 4,
    "CANCEL": 5,
    "CLOSE": 6,
    "EXIT": 7,
}
_CODE_TO_CMD: dict[int, str] = {v: k for k, v in _CMD_CODES.items()}

# Frame header: 4B magic | 1B version | 1B msg_kind (0=req, 1=resp) | 1B cmd/status | 4B body_len
_HEADER_STRUCT = struct.Struct("<4sBBBI")


def _pack_str(val: str) -> bytes:
    raw = val.encode("utf-8")
    if len(raw) > _MAX_STRING_BYTES:
        raise ValueError(f"Protocol string exceeds limit ({len(raw)} > {_MAX_STRING_BYTES})")
    return struct.pack("<H", len(raw)) + raw


def _unpack_str(buf: memoryview, offset: int) -> tuple[str, int]:
    if offset + 2 > len(buf):
        raise ValueError("Truncated string length in protocol frame")
    (str_len,) = struct.unpack_from("<H", buf, offset)
    offset += 2
    if str_len > _MAX_STRING_BYTES or offset + str_len > len(buf):
        raise ValueError("Invalid or truncated string payload in protocol frame")
    return bytes(buf[offset : offset + str_len]).decode("utf-8"), offset + str_len


def _pack_bytes(val: bytes) -> bytes:
    return struct.pack("<I", len(val)) + val


def _unpack_bytes(buf: memoryview, offset: int) -> tuple[bytes, int]:
    if offset + 4 > len(buf):
        raise ValueError("Truncated bytes length in protocol frame")
    (data_len,) = struct.unpack_from("<I", buf, offset)
    offset += 4
    if offset + data_len > len(buf):
        raise ValueError("Truncated bytes payload in protocol frame")
    return bytes(buf[offset : offset + data_len]), offset + data_len


@dataclass(frozen=True)
class HelperRequest:
    """Binary request sent from unelevated client to elevated helper.

    Note (CLAUDE.md Rule 11): OPEN accepts disk identity attributes ONLY, never a device path.
    """

    command: str  # "AUTH", "PING", "OPEN", "READ", "CANCEL", "CLOSE", "EXIT"
    handle_id: str = ""
    disk_number: int = -1
    expected_vendor: str = ""
    expected_product: str = ""
    expected_serial: str = ""
    expected_capacity_bytes: int = 0
    expected_sector0_hash: str = ""
    allow_fixed: bool = False
    offset: int = 0
    length: int = 0
    auth_secret: bytes = b""

    def serialize(self) -> bytes:
        cmd = self.command.upper()
        cmd_code = _CMD_CODES.get(cmd)
        if cmd_code is None:
            raise ValueError(f"Unknown helper request command: {self.command!r}")

        if cmd == "AUTH":
            body = _pack_bytes(self.auth_secret)
        elif cmd == "OPEN":
            body = (
                struct.pack(
                    "<iQB",
                    int(self.disk_number),
                    int(self.expected_capacity_bytes),
                    1 if self.allow_fixed else 0,
                )
                + _pack_str(self.expected_vendor)
                + _pack_str(self.expected_product)
                + _pack_str(self.expected_serial)
                + _pack_str(self.expected_sector0_hash)
            )
        elif cmd == "READ":
            if self.offset < 0 or self.length < 0:
                raise ValueError(f"Invalid READ bounds: offset={self.offset}, length={self.length}")
            body = _pack_str(self.handle_id) + struct.pack("<QI", self.offset, self.length)
        elif cmd in ("CANCEL", "CLOSE"):
            body = _pack_str(self.handle_id)
        else:  # PING, EXIT
            body = b""

        return _HEADER_STRUCT.pack(_FRAME_MAGIC, _PROTOCOL_VERSION, 0, cmd_code, len(body)) + body

    @classmethod
    def deserialize(cls, raw_frame: bytes) -> HelperRequest:
        if len(raw_frame) < _HEADER_STRUCT.size:
            raise ValueError("Truncated helper request frame header")
        magic, ver, kind, cmd_code, body_len = _HEADER_STRUCT.unpack_from(raw_frame, 0)
        if magic != _FRAME_MAGIC or ver != _PROTOCOL_VERSION or kind != 0:
            raise ValueError("Invalid helper request frame magic or version")
        cmd = _CODE_TO_CMD.get(cmd_code)
        if cmd is None:
            raise ValueError(f"Unknown helper command code: {cmd_code}")
        if _HEADER_STRUCT.size + body_len != len(raw_frame):
            raise ValueError("Helper request frame length mismatch")

        view = memoryview(raw_frame)[_HEADER_STRUCT.size :]
        if cmd == "AUTH":
            secret, pos = _unpack_bytes(view, 0)
            if pos != len(view):
                raise ValueError("Trailing bytes in AUTH request")
            return cls(command=cmd, auth_secret=secret)
        if cmd == "OPEN":
            if len(view) < 13:
                raise ValueError("Truncated OPEN request payload")
            disk_num, cap, allow_fixed_b = struct.unpack_from("<iQB", view, 0)
            pos = 13
            vendor, pos = _unpack_str(view, pos)
            product, pos = _unpack_str(view, pos)
            serial, pos = _unpack_str(view, pos)
            sec0_hash, pos = _unpack_str(view, pos)
            if pos != len(view):
                raise ValueError("Trailing bytes in OPEN request")
            return cls(
                command=cmd,
                disk_number=disk_num,
                expected_capacity_bytes=cap,
                allow_fixed=bool(allow_fixed_b),
                expected_vendor=vendor,
                expected_product=product,
                expected_serial=serial,
                expected_sector0_hash=sec0_hash,
            )
        if cmd == "READ":
            handle_id, pos = _unpack_str(view, 0)
            if pos + 12 != len(view):
                raise ValueError("Invalid READ payload size")
            offset, length = struct.unpack_from("<QI", view, pos)
            return cls(command=cmd, handle_id=handle_id, offset=offset, length=length)
        if cmd in ("CANCEL", "CLOSE"):
            handle_id, pos = _unpack_str(view, 0)
            if pos != len(view):
                raise ValueError("Trailing bytes in handle request")
            return cls(command=cmd, handle_id=handle_id)
        if len(view) != 0:
            raise ValueError(f"Unexpected payload in {cmd} request")
        return cls(command=cmd)


@dataclass(frozen=True)
class HelperResponse:
    """Binary response sent from elevated helper to unelevated client."""

    success: bool
    error: str = ""
    handle_id: str = ""
    size_bytes: int = 0
    sector_size: int = 512
    vendor: str = ""
    product: str = ""
    serial: str = ""
    sector0_hash: str = ""
    bus_type: str = "Unknown"
    is_removable: bool | None = None
    data: bytes = b""

    def get_data_bytes(self) -> bytes:
        """Return raw binary payload bytes."""
        return self.data

    def serialize(self) -> bytes:
        rem_flag = 2 if self.is_removable is None else (1 if self.is_removable else 0)
        body = (
            _pack_str(self.error)
            + _pack_str(self.handle_id)
            + struct.pack("<QIB", self.size_bytes, self.sector_size, rem_flag)
            + _pack_str(self.vendor)
            + _pack_str(self.product)
            + _pack_str(self.serial)
            + _pack_str(self.sector0_hash)
            + _pack_str(self.bus_type)
            + _pack_bytes(self.data)
        )
        status_byte = 1 if self.success else 0
        return (
            _HEADER_STRUCT.pack(_FRAME_MAGIC, _PROTOCOL_VERSION, 1, status_byte, len(body)) + body
        )

    @classmethod
    def deserialize(cls, raw_frame: bytes) -> HelperResponse:
        if len(raw_frame) < _HEADER_STRUCT.size:
            raise ValueError("Truncated helper response frame header")
        magic, ver, kind, status_byte, body_len = _HEADER_STRUCT.unpack_from(raw_frame, 0)
        if magic != _FRAME_MAGIC or ver != _PROTOCOL_VERSION or kind != 1:
            raise ValueError("Invalid helper response frame magic or version")
        if _HEADER_STRUCT.size + body_len != len(raw_frame):
            raise ValueError("Helper response frame length mismatch")

        view = memoryview(raw_frame)[_HEADER_STRUCT.size :]
        error, pos = _unpack_str(view, 0)
        handle_id, pos = _unpack_str(view, pos)
        if pos + 13 > len(view):
            raise ValueError("Truncated helper response metadata")
        size_bytes, sector_size, rem_flag = struct.unpack_from("<QIB", view, pos)
        pos += 13
        vendor, pos = _unpack_str(view, pos)
        product, pos = _unpack_str(view, pos)
        serial, pos = _unpack_str(view, pos)
        sector0_hash, pos = _unpack_str(view, pos)
        bus_type, pos = _unpack_str(view, pos)
        data, pos = _unpack_bytes(view, pos)
        if pos != len(view):
            raise ValueError("Trailing bytes in helper response")

        is_removable: bool | None = None if rem_flag == 2 else (rem_flag == 1)
        return cls(
            success=(status_byte == 1),
            error=error,
            handle_id=handle_id,
            size_bytes=size_bytes,
            sector_size=sector_size,
            vendor=vendor,
            product=product,
            serial=serial,
            sector0_hash=sector0_hash,
            bus_type=bus_type,
            is_removable=is_removable,
            data=data,
        )
