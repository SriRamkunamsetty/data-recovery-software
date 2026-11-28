"""Read-only Virtual Hard Disk (VHD) container parser (Fixed & Dynamic BAT)."""

import struct
from dataclasses import dataclass
from typing import BinaryIO

from recoverx.infrastructure.storage.base import DeviceReadError

VHD_COOKIE = b"conectix"
VHD_DYNAMIC_COOKIE = b"cxsparse"
VHD_FOOTER_SIZE = 512
VHD_DYNAMIC_HEADER_SIZE = 1024
VHD_SECTOR_SIZE = 512
VHD_SPARSE_ENTRY = 0xFFFFFFFF
MAX_VHD_TABLE_ENTRIES = 2_000_000

DISK_TYPE_FIXED = 2
DISK_TYPE_DYNAMIC = 3
DISK_TYPE_DIFFERENCING = 4


class DynamicVhdReader:
    """Thread-safe (caller-locked) reader for Dynamic VHD (DiskType=3) containers."""

    def __init__(
        self,
        file_size: int,
        logical_size: int,
        block_size: int,
        bat: tuple[int, ...],
    ) -> None:
        self._file_size = file_size
        self._logical_size = logical_size
        self._block_size = block_size
        self._bat = bat

        sectors_per_block = block_size // VHD_SECTOR_SIZE
        self._bitmap_bytes = (sectors_per_block + 7) // 8
        bitmap_sectors = (self._bitmap_bytes + VHD_SECTOR_SIZE - 1) // VHD_SECTOR_SIZE
        self._bitmap_padded_bytes = bitmap_sectors * VHD_SECTOR_SIZE

    @property
    def logical_size(self) -> int:
        """Logical virtual disk capacity in bytes."""
        return self._logical_size

    @property
    def block_size(self) -> int:
        """Dynamic VHD block size in bytes."""
        return self._block_size

    def read_at_unlocked(self, handle: BinaryIO, offset: int, length: int) -> bytes:
        """Read `length` logical bytes starting at `offset` (caller must hold _io_lock)."""
        if length == 0:
            return b""

        payload_limit = self._file_size - VHD_FOOTER_SIZE
        result = bytearray()
        remaining = length
        cur_offset = offset

        while remaining > 0:
            block_idx = cur_offset // self._block_size
            in_block_offset = cur_offset % self._block_size
            chunk_len = min(remaining, self._block_size - in_block_offset)

            if block_idx >= len(self._bat):
                raise DeviceReadError(
                    f"VHD block index {block_idx} exceeds BAT size {len(self._bat)}."
                )

            bat_entry = self._bat[block_idx]
            if bat_entry == VHD_SPARSE_ENTRY:
                result.extend(b"\x00" * chunk_len)
            else:
                block_file_offset = bat_entry * VHD_SECTOR_SIZE
                data_base = block_file_offset + self._bitmap_padded_bytes
                if (
                    data_base > payload_limit
                    or data_base + in_block_offset + chunk_len > payload_limit
                ):
                    raise DeviceReadError(
                        f"VHD block {block_idx} at sector {bat_entry} extends past image footer."
                    )

                try:
                    handle.seek(block_file_offset)
                    bitmap = handle.read(self._bitmap_bytes)
                except OSError as exc:
                    raise DeviceReadError(
                        f"I/O error reading VHD bitmap for block {block_idx}: {exc}"
                    ) from exc

                if len(bitmap) != self._bitmap_bytes:
                    raise DeviceReadError(
                        f"Short read reading VHD bitmap for block {block_idx}: "
                        f"expected {self._bitmap_bytes} bytes, got {len(bitmap)}."
                    )

                self._read_allocated_block_range(
                    handle=handle,
                    block_idx=block_idx,
                    data_base=data_base,
                    bitmap=bitmap,
                    in_block_offset=in_block_offset,
                    chunk_len=chunk_len,
                    out=result,
                )

            cur_offset += chunk_len
            remaining -= chunk_len

        return bytes(result)

    def _read_allocated_block_range(
        self,
        handle: BinaryIO,
        block_idx: int,
        data_base: int,
        bitmap: bytes,
        in_block_offset: int,
        chunk_len: int,
        out: bytearray,
    ) -> None:
        """Read sectors inside an allocated block, zero-filling sectors with unset bitmap bits."""
        start_sec = in_block_offset // VHD_SECTOR_SIZE
        end_sec = (in_block_offset + chunk_len - 1) // VHD_SECTOR_SIZE

        for sec in range(start_sec, end_sec + 1):
            sec_start = sec * VHD_SECTOR_SIZE
            slice_start = max(0, in_block_offset - sec_start)
            slice_end = min(VHD_SECTOR_SIZE, (in_block_offset + chunk_len) - sec_start)
            slice_len = slice_end - slice_start

            is_allocated = (bitmap[sec >> 3] & (0x80 >> (sec & 7))) != 0
            if not is_allocated:
                out.extend(b"\x00" * slice_len)
                continue

            try:
                handle.seek(data_base + sec_start + slice_start)
                sec_data = handle.read(slice_len)
            except OSError as exc:
                raise DeviceReadError(
                    f"I/O error reading VHD block {block_idx} sector {sec}: {exc}"
                ) from exc

            if len(sec_data) != slice_len:
                raise DeviceReadError(
                    f"Short read in VHD block {block_idx} sector {sec}: "
                    f"expected {slice_len} bytes, got {len(sec_data)}."
                )
            out.extend(sec_data)


@dataclass(frozen=True)
class VhdContainer:
    """Detected VHD container metadata and optional dynamic BAT reader."""

    disk_type: int
    logical_size: int
    dynamic: DynamicVhdReader | None


def open_vhd_container(
    handle: BinaryIO,
    file_size: int,
    sector_size: int = VHD_SECTOR_SIZE,
) -> VhdContainer | None:
    """Detect and parse a VHD footer if present at the end of `handle`.

    Returns None when the file does not end with a `conectix` VHD footer.
    Raises DeviceReadError for unsupported or corrupt VHD structures.
    """
    if file_size < VHD_FOOTER_SIZE:
        return None

    try:
        handle.seek(file_size - VHD_FOOTER_SIZE)
        footer = handle.read(VHD_FOOTER_SIZE)
    except OSError as exc:
        raise DeviceReadError(f"I/O error reading VHD footer: {exc}") from exc

    if len(footer) != VHD_FOOTER_SIZE or footer[:8] != VHD_COOKIE:
        return None

    (data_offset,) = struct.unpack(">Q", footer[16:24])
    (current_size,) = struct.unpack(">Q", footer[48:56])
    (disk_type,) = struct.unpack(">I", footer[60:64])

    if disk_type == DISK_TYPE_FIXED:
        return VhdContainer(
            disk_type=DISK_TYPE_FIXED,
            logical_size=file_size - VHD_FOOTER_SIZE,
            dynamic=None,
        )

    if disk_type == DISK_TYPE_DIFFERENCING:
        raise DeviceReadError("Differencing VHD chains require parent image and are not supported.")

    if disk_type != DISK_TYPE_DYNAMIC:
        raise DeviceReadError(f"Unsupported VHD disk type: {disk_type}.")

    dynamic_reader = _parse_dynamic_vhd(
        handle=handle,
        file_size=file_size,
        data_offset=data_offset,
        current_size=current_size,
        sector_size=sector_size,
    )
    return VhdContainer(
        disk_type=DISK_TYPE_DYNAMIC,
        logical_size=dynamic_reader.logical_size,
        dynamic=dynamic_reader,
    )


def _parse_dynamic_vhd(
    handle: BinaryIO,
    file_size: int,
    data_offset: int,
    current_size: int,
    sector_size: int,
) -> DynamicVhdReader:
    """Parse and validate a Dynamic VHD (`cxsparse`) header and BAT."""
    payload_limit = file_size - VHD_FOOTER_SIZE
    if data_offset == 0xFFFFFFFFFFFFFFFF or data_offset + VHD_DYNAMIC_HEADER_SIZE > payload_limit:
        raise DeviceReadError("Invalid VHD dynamic header offset.")

    try:
        handle.seek(data_offset)
        dyn_header = handle.read(VHD_DYNAMIC_HEADER_SIZE)
    except OSError as exc:
        raise DeviceReadError(f"I/O error reading VHD dynamic header: {exc}") from exc

    if len(dyn_header) != VHD_DYNAMIC_HEADER_SIZE or dyn_header[:8] != VHD_DYNAMIC_COOKIE:
        raise DeviceReadError("Invalid VHD dynamic header cookie: expected 'cxsparse'.")

    (table_offset,) = struct.unpack(">Q", dyn_header[16:24])
    (max_table_entries,) = struct.unpack(">I", dyn_header[28:32])
    (block_size,) = struct.unpack(">I", dyn_header[32:36])

    min_block_size = max(VHD_SECTOR_SIZE, sector_size)
    if block_size < min_block_size or (block_size & (block_size - 1)) != 0:
        raise DeviceReadError(
            f"Invalid VHD block size {block_size}: must be power-of-two >= {min_block_size}."
        )

    if max_table_entries > MAX_VHD_TABLE_ENTRIES:
        raise DeviceReadError(
            f"VHD MaxTableEntries {max_table_entries} exceeds limit {MAX_VHD_TABLE_ENTRIES}."
        )

    if current_size > max_table_entries * block_size:
        raise DeviceReadError("VHD CurrentSize exceeds Block Allocation Table capacity.")

    bat_byte_len = max_table_entries * 4
    if table_offset + bat_byte_len > payload_limit:
        raise DeviceReadError("VHD Block Allocation Table extends past image footer.")

    try:
        handle.seek(table_offset)
        bat_bytes = handle.read(bat_byte_len)
    except OSError as exc:
        raise DeviceReadError(f"I/O error reading VHD Block Allocation Table: {exc}") from exc

    if len(bat_bytes) != bat_byte_len:
        raise DeviceReadError(
            f"Short read reading VHD BAT: expected {bat_byte_len} bytes, got {len(bat_bytes)}."
        )

    bat = struct.unpack(f">{max_table_entries}I", bat_bytes) if max_table_entries > 0 else ()
    return DynamicVhdReader(
        file_size=file_size,
        logical_size=current_size,
        block_size=block_size,
        bat=bat,
    )
