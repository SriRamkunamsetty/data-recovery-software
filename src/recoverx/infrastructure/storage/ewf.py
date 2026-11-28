"""Read-only Expert Witness Format (EWF v1 / E01) container parser."""

import os
import struct
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from recoverx.infrastructure.storage.base import DeviceReadError

EWF_SIGNATURE = b"EVF\x09\x0d\x0a\xff\x00"
EWF_FILE_HEADER_SIZE = 13
EWF_SECTION_DESC_SIZE = 76
EWF_TABLE_HEADER_SIZE = 24
EWF_COMPRESSED_FLAG = 0x80000000
EWF_OFFSET_MASK = 0x7FFFFFFF
EWF_MAX_CHUNK_SIZE = 64 * 1024 * 1024
EWF_MAX_CHUNKS = 50_000_000
EWF_CACHE_MAX_ENTRIES = 32


@dataclass(frozen=True)
class _EwfVolumeInfo:
    """Geometry parsed from an EWF `volume` or `disk` section."""

    chunk_count: int
    sectors_per_chunk: int
    bytes_per_sector: int
    sector_count: int

    @property
    def chunk_size(self) -> int:
        return self.sectors_per_chunk * self.bytes_per_sector

    @property
    def logical_size(self) -> int:
        return self.sector_count * self.bytes_per_sector


@dataclass(frozen=True)
class _ChunkLocation:
    """Physical location of a single EWF chunk in a segment file."""

    segment_index: int
    offset: int
    stored_size: int
    is_compressed: bool


class EwfContainerReader:
    """Thread-safe (caller-locked) reader for single- or multi-segment EWF v1 (E01) images."""

    def __init__(
        self,
        segment_handles: list[BinaryIO],
        volume: _EwfVolumeInfo,
        chunks: tuple[_ChunkLocation, ...],
    ) -> None:
        self._segment_handles = segment_handles
        self._volume = volume
        self._chunks = chunks
        self._chunk_size = volume.chunk_size
        self._logical_size = volume.logical_size
        self._chunk_cache: OrderedDict[int, bytes] = OrderedDict()

    @property
    def logical_size(self) -> int:
        """Total logical disk capacity in bytes."""
        return self._logical_size

    @property
    def bytes_per_sector(self) -> int:
        """Logical sector size reported by the EWF volume section."""
        return self._volume.bytes_per_sector

    def read_at_unlocked(self, offset: int, length: int) -> bytes:
        """Read `length` logical bytes starting at `offset` (caller must hold _io_lock)."""
        if length == 0:
            return b""

        out = bytearray()
        remaining = length
        cur_offset = offset

        while remaining > 0:
            chunk_idx = cur_offset // self._chunk_size
            in_chunk = cur_offset % self._chunk_size
            to_copy = min(remaining, self._chunk_size - in_chunk)

            chunk_data = self._get_chunk_unlocked(chunk_idx)
            if in_chunk + to_copy > len(chunk_data):
                raise DeviceReadError(
                    f"Truncated EWF chunk {chunk_idx}: expected at least "
                    f"{in_chunk + to_copy} bytes, got {len(chunk_data)}."
                )

            out.extend(chunk_data[in_chunk : in_chunk + to_copy])
            cur_offset += to_copy
            remaining -= to_copy

        return bytes(out)

    def _get_chunk_unlocked(self, chunk_idx: int) -> bytes:
        """Fetch a chunk from the bounded LRU cache or read and decode it from disk."""
        cached = self._chunk_cache.get(chunk_idx)
        if cached is not None:
            self._chunk_cache.move_to_end(chunk_idx)
            return cached

        if chunk_idx < 0 or chunk_idx >= len(self._chunks):
            raise DeviceReadError(
                f"EWF chunk index {chunk_idx} out of range (total {len(self._chunks)})."
            )

        loc = self._chunks[chunk_idx]
        handle = self._segment_handles[loc.segment_index]

        try:
            handle.seek(loc.offset)
            raw = handle.read(loc.stored_size)
        except OSError as exc:
            raise DeviceReadError(
                f"I/O error reading EWF chunk {chunk_idx} in segment {loc.segment_index + 1}: {exc}"
            ) from exc

        if len(raw) != loc.stored_size:
            raise DeviceReadError(
                f"Short read on EWF chunk {chunk_idx}: expected {loc.stored_size} bytes, "
                f"got {len(raw)}."
            )

        valid_len = min(self._chunk_size, self._logical_size - chunk_idx * self._chunk_size)

        if loc.is_compressed:
            data = _decompress_ewf_chunk(
                raw=raw,
                chunk_idx=chunk_idx,
                chunk_size=self._chunk_size,
                valid_len=valid_len,
            )
        else:
            if len(raw) < valid_len:
                raise DeviceReadError(
                    f"Truncated uncompressed EWF chunk {chunk_idx}: expected at least "
                    f"{valid_len} bytes, got {len(raw)}."
                )
            data = raw[: min(len(raw), self._chunk_size)]

        self._chunk_cache[chunk_idx] = data
        if len(self._chunk_cache) > EWF_CACHE_MAX_ENTRIES:
            self._chunk_cache.popitem(last=False)

        return data

    def close_siblings(self) -> None:
        """Close any additional opened segment handles (index 0 is owned by DiskImageReader)."""
        for handle in self._segment_handles[1:]:
            if not handle.closed:
                handle.close()
        self._chunk_cache.clear()


def _decompress_ewf_chunk(
    raw: bytes,
    chunk_idx: int,
    chunk_size: int,
    valid_len: int,
) -> bytes:
    """Decompress a zlib-encoded EWF chunk with bounded output size."""
    max_out = chunk_size + 4096
    decomp = zlib.decompressobj()
    try:
        data = decomp.decompress(raw, max_out)
        if decomp.unconsumed_tail:
            raise DeviceReadError(
                f"EWF chunk {chunk_idx} decompressed output exceeded safe bound ({max_out} bytes)."
            )
        if not decomp.eof:
            raise DeviceReadError(f"Truncated zlib stream in EWF chunk {chunk_idx}.")
        tail = decomp.flush()
        if tail:
            data += tail
    except zlib.error as exc:
        raise DeviceReadError(
            f"Corrupt or encrypted EWF chunk {chunk_idx} (zlib error): {exc}"
        ) from exc

    if len(data) > chunk_size:
        raise DeviceReadError(
            f"EWF chunk {chunk_idx} decompressed size {len(data)} exceeds chunk_size {chunk_size}."
        )
    if len(data) < valid_len:
        raise DeviceReadError(
            f"Truncated EWF chunk {chunk_idx}: decompressed {len(data)} bytes, "
            f"expected at least {valid_len}."
        )
    return data


def _segment_extension(segment_number: int, uppercase: bool) -> str:
    """Compute the standard EWF segment extension (.e01-.e99, .eaa-.ezz)."""
    if 1 <= segment_number <= 99:
        return f".E{segment_number:02d}" if uppercase else f".e{segment_number:02d}"
    if 100 <= segment_number <= 775:
        idx = segment_number - 100
        base = 65 if uppercase else 97
        letters = chr(base + idx // 26) + chr(base + idx % 26)
        return f".E{letters}" if uppercase else f".e{letters}"
    raise DeviceReadError(f"EWF segment number {segment_number} exceeds supported .EZZ limit.")


def _find_next_segment_path(first_path: Path, segment_number: int) -> Path | None:
    """Locate sibling segment file for `segment_number` in the same parent folder."""
    prefer_upper = first_path.suffix.isupper()
    for upper in (prefer_upper, not prefer_upper):
        ext = _segment_extension(segment_number, upper)
        candidate = first_path.with_name(first_path.stem + ext)
        if candidate.is_file():
            return candidate
    return None


def _read_exact(handle: BinaryIO, offset: int, size: int, label: str) -> bytes:
    """Seek and read an exact byte count, raising DeviceReadError on short/failed read."""
    try:
        handle.seek(offset)
        data = handle.read(size)
    except OSError as exc:
        raise DeviceReadError(f"I/O error reading {label} at offset {offset}: {exc}") from exc
    if len(data) != size:
        raise DeviceReadError(
            f"Truncated {label} at offset {offset}: expected {size} bytes, got {len(data)}."
        )
    return data


def _parse_volume_section(payload: bytes) -> _EwfVolumeInfo:
    """Parse and validate an EWF `volume` or `disk` metadata section."""
    if len(payload) < 24:
        raise DeviceReadError("Truncated EWF volume/disk metadata section.")

    _, chunk_count, sectors_per_chunk, bytes_per_sector, sector_count = struct.unpack(
        "<IIIIQ", payload[:24]
    )

    if bytes_per_sector < 512 or (bytes_per_sector & (bytes_per_sector - 1)) != 0:
        raise DeviceReadError(f"Invalid EWF bytes_per_sector: {bytes_per_sector}.")

    if sectors_per_chunk == 0:
        raise DeviceReadError("Invalid EWF sectors_per_chunk: must be > 0.")

    chunk_size = sectors_per_chunk * bytes_per_sector
    if chunk_size > EWF_MAX_CHUNK_SIZE:
        raise DeviceReadError(
            f"EWF chunk size {chunk_size} exceeds maximum supported {EWF_MAX_CHUNK_SIZE}."
        )

    if chunk_count > EWF_MAX_CHUNKS:
        raise DeviceReadError(
            f"EWF chunk count {chunk_count} exceeds maximum supported {EWF_MAX_CHUNKS}."
        )

    if sector_count > 0 and chunk_count * sectors_per_chunk < sector_count:
        raise DeviceReadError(
            "EWF volume metadata inconsistent: chunk_count * sectors_per_chunk < sector_count."
        )

    return _EwfVolumeInfo(
        chunk_count=chunk_count,
        sectors_per_chunk=sectors_per_chunk,
        bytes_per_sector=bytes_per_sector,
        sector_count=sector_count,
    )


def _parse_table_section(
    handle: BinaryIO,
    seg_idx: int,
    seg_size: int,
    payload_start: int,
    payload_end: int,
    sectors_ranges: list[tuple[int, int]],
) -> list[_ChunkLocation]:
    """Parse an EWF `table` (or fallback `table2`) section into chunk locations."""
    payload_len = payload_end - payload_start
    if payload_len < EWF_TABLE_HEADER_SIZE:
        raise DeviceReadError("Truncated EWF table section header.")

    tbl_hdr = _read_exact(handle, payload_start, EWF_TABLE_HEADER_SIZE, "EWF table header")
    entry_count, _, table_base_offset = struct.unpack("<IIQ", tbl_hdr[:16])

    if entry_count > EWF_MAX_CHUNKS:
        raise DeviceReadError(f"EWF table entry_count {entry_count} exceeds maximum.")

    entries_bytes_len = entry_count * 4
    if EWF_TABLE_HEADER_SIZE + entries_bytes_len > payload_len:
        raise DeviceReadError("Truncated EWF table entries array.")

    if entry_count == 0:
        return []

    raw_entries_bytes = _read_exact(
        handle,
        payload_start + EWF_TABLE_HEADER_SIZE,
        entries_bytes_len,
        "EWF table entries",
    )
    entries = struct.unpack(f"<{entry_count}I", raw_entries_bytes)

    first_chunk_off = table_base_offset + (entries[0] & EWF_OFFSET_MASK)
    matching_range: tuple[int, int] | None = None
    for s_start, s_end in reversed(sectors_ranges):
        if s_start <= first_chunk_off < s_end:
            matching_range = (s_start, s_end)
            break

    if matching_range is None:
        raise DeviceReadError("EWF table references offset outside any sectors section.")

    s_start, s_end = matching_range
    locations: list[_ChunkLocation] = []
    for idx, raw_entry in enumerate(entries):
        is_compressed = bool(raw_entry & EWF_COMPRESSED_FLAG)
        chunk_offset = table_base_offset + (raw_entry & EWF_OFFSET_MASK)
        if idx + 1 < entry_count:
            next_chunk_offset = table_base_offset + (entries[idx + 1] & EWF_OFFSET_MASK)
        else:
            next_chunk_offset = s_end

        stored_size = next_chunk_offset - chunk_offset
        if (
            chunk_offset < s_start
            or stored_size <= 0
            or next_chunk_offset > s_end
            or next_chunk_offset > seg_size
        ):
            raise DeviceReadError(
                f"Corrupt or truncated EWF chunk entry {idx} in segment {seg_idx + 1}."
            )

        locations.append(
            _ChunkLocation(
                segment_index=seg_idx,
                offset=chunk_offset,
                stored_size=stored_size,
                is_compressed=is_compressed,
            )
        )

    return locations


def open_ewf_container(
    first_path: Path,
    first_handle: BinaryIO,
    first_file_size: int,
) -> EwfContainerReader | None:
    """Detect and open an EWF v1 (E01) image if `first_handle` starts with EVF signature.

    Returns None when the file does not start with the EWF v1 signature.
    Raises DeviceReadError on corrupt headers, checksum mismatches, missing segments,
    or truncated streams. Sibling segment handles opened here are closed on error.
    """
    is_e01_extension = first_path.suffix.lower() == ".e01"
    if first_file_size < EWF_FILE_HEADER_SIZE:
        if is_e01_extension:
            raise DeviceReadError("Truncated E01 file: smaller than 13-byte EWF header.")
        return None

    header = _read_exact(first_handle, 0, EWF_FILE_HEADER_SIZE, "EWF file header")
    if header[:8] != EWF_SIGNATURE:
        if is_e01_extension:
            raise DeviceReadError("Invalid E01 file header signature: expected EVF magic.")
        return None

    segment_handles: list[BinaryIO] = [first_handle]
    volume_info: _EwfVolumeInfo | None = None
    chunks: list[_ChunkLocation] = []

    try:
        seg_idx = 0
        cur_handle = first_handle
        cur_size = first_file_size

        while True:
            if seg_idx > 0:
                hdr = _read_exact(cur_handle, 0, EWF_FILE_HEADER_SIZE, "EWF segment header")
                if hdr[:8] != EWF_SIGNATURE:
                    raise DeviceReadError(f"Invalid EWF signature in segment {seg_idx + 1}.")

            terminated_with, seg_volume, seg_chunks = _walk_ewf_segment(
                handle=cur_handle,
                seg_idx=seg_idx,
                seg_size=cur_size,
                has_volume=volume_info is not None,
            )

            if volume_info is None and seg_volume is not None:
                volume_info = seg_volume
            chunks.extend(seg_chunks)

            if terminated_with == "done":
                break

            next_seg_num = seg_idx + 2
            next_path = _find_next_segment_path(first_path, next_seg_num)
            if next_path is None:
                raise DeviceReadError(
                    f"Missing EWF continuation segment {next_seg_num} for {first_path.name}."
                )

            next_handle = open(next_path, "rb")  # noqa: SIM115
            if next_handle.writable():
                next_handle.close()
                raise PermissionError(f"EWF segment handle must be read-only: {next_path}")

            segment_handles.append(next_handle)
            cur_handle = next_handle
            cur_size = os.path.getsize(next_path)
            seg_idx += 1

        if volume_info is None:
            raise DeviceReadError("Missing EWF volume/disk metadata section.")

        if len(chunks) != volume_info.chunk_count:
            raise DeviceReadError(
                f"EWF chunk count mismatch: volume declares {volume_info.chunk_count}, "
                f"parsed {len(chunks)}."
            )

        return EwfContainerReader(
            segment_handles=segment_handles,
            volume=volume_info,
            chunks=tuple(chunks),
        )
    except Exception:
        for extra_handle in segment_handles[1:]:
            if not extra_handle.closed:
                extra_handle.close()
        raise


def _walk_ewf_segment(
    handle: BinaryIO,
    seg_idx: int,
    seg_size: int,
    has_volume: bool,
) -> tuple[str, _EwfVolumeInfo | None, list[_ChunkLocation]]:
    """Walk all 76-byte section descriptors in a single EWF segment file."""
    cur_offset = EWF_FILE_HEADER_SIZE
    visited: set[int] = set()
    sectors_ranges: list[tuple[int, int]] = []
    seg_chunks: list[_ChunkLocation] = []
    seg_volume: _EwfVolumeInfo | None = None
    table_seen_for_sectors = False

    while True:
        if cur_offset in visited:
            raise DeviceReadError(
                f"Cycle detected in EWF section chain at offset {cur_offset} "
                f"(segment {seg_idx + 1})."
            )
        visited.add(cur_offset)

        if cur_offset + EWF_SECTION_DESC_SIZE > seg_size:
            raise DeviceReadError(
                f"Truncated EWF section descriptor at offset {cur_offset} (segment {seg_idx + 1})."
            )

        desc = _read_exact(handle, cur_offset, EWF_SECTION_DESC_SIZE, "EWF section descriptor")
        (stored_adler,) = struct.unpack("<I", desc[72:76])
        calc_adler = zlib.adler32(desc[:72]) & 0xFFFFFFFF
        if stored_adler != calc_adler:
            raise DeviceReadError(
                f"EWF section descriptor checksum mismatch at offset {cur_offset} "
                f"(segment {seg_idx + 1})."
            )

        raw_type = desc[0:16].split(b"\x00", 1)[0]
        try:
            sec_type = raw_type.decode("ascii")
        except UnicodeDecodeError as exc:
            raise DeviceReadError(
                f"Invalid EWF section type bytes at offset {cur_offset}."
            ) from exc

        next_offset, sec_size = struct.unpack("<QQ", desc[16:32])

        if sec_type in ("done", "next"):
            return sec_type, seg_volume, seg_chunks

        if next_offset < cur_offset + EWF_SECTION_DESC_SIZE or next_offset > seg_size:
            raise DeviceReadError(
                f"Invalid EWF next_offset {next_offset} in '{sec_type}' section "
                f"at offset {cur_offset} (segment {seg_idx + 1})."
            )

        if sec_size > 0 and (sec_size < EWF_SECTION_DESC_SIZE or cur_offset + sec_size > seg_size):
            raise DeviceReadError(
                f"Invalid EWF section size {sec_size} in '{sec_type}' section "
                f"at offset {cur_offset} (segment {seg_idx + 1})."
            )

        payload_start = cur_offset + EWF_SECTION_DESC_SIZE
        payload_end = (cur_offset + sec_size) if sec_size > 0 else next_offset

        if sec_type in ("volume", "disk") or (
            sec_type == "data" and not has_volume and seg_volume is None
        ):
            payload = _read_exact(
                handle,
                payload_start,
                min(payload_end - payload_start, 64),
                f"EWF {sec_type} section",
            )
            seg_volume = _parse_volume_section(payload)
        elif sec_type == "sectors":
            sectors_ranges.append((payload_start, payload_end))
            table_seen_for_sectors = False
        elif sec_type == "table" or (sec_type == "table2" and not table_seen_for_sectors):
            seg_chunks.extend(
                _parse_table_section(
                    handle=handle,
                    seg_idx=seg_idx,
                    seg_size=seg_size,
                    payload_start=payload_start,
                    payload_end=payload_end,
                    sectors_ranges=sectors_ranges,
                )
            )
            table_seen_for_sectors = True

        if next_offset == seg_size:
            raise DeviceReadError(
                f"Truncated EWF segment {seg_idx + 1}: missing 'done' or 'next' section."
            )

        cur_offset = next_offset
