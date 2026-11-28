"""Shared candidate byte-stream reader for contiguous, multi-extent, and resident files."""

from __future__ import annotations

from collections.abc import Callable, Iterator

from recoverx.domain.candidate import RecoveryCandidate
from recoverx.filesystems.ntfs.attributes import NtfsResidentAttribute
from recoverx.filesystems.ntfs.lznt1 import iter_ntfs_compressed_extents
from recoverx.filesystems.ntfs.mft_record import MftRecord
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice

_DEFAULT_MFT_RECORD_SIZE = 1024


def _safe_sector_size(sector_size: int) -> int:
    """Validate NTFS resident sector size (power of two >= 512 and <= 65536)."""
    if (
        isinstance(sector_size, int)
        and 512 <= sector_size <= 65536
        and (sector_size & (sector_size - 1)) == 0
    ):
        return sector_size
    return 512


def read_resident_bytes(
    read_fn: Callable[[int, int], bytes],
    candidate: RecoveryCandidate,
) -> bytes:
    """Extract resident $DATA payload from an NTFS MFT record after applying USN fixups."""
    if candidate.resident_mft_offset is None or candidate.resident_mft_offset < 0:
        return b""
    sector_size = _safe_sector_size(candidate.resident_sector_size)
    raw_rec = read_fn(candidate.resident_mft_offset, _DEFAULT_MFT_RECORD_SIZE)
    if len(raw_rec) < 48:
        return b""
    record = MftRecord.from_bytes(raw_rec, sector_size=sector_size)
    attr = record.data_attribute
    if not isinstance(attr, NtfsResidentAttribute):
        return b""
    target = min(candidate.size_bytes, attr.value_length, len(attr.data))
    return attr.data[:target]


def iter_candidate_chunks(
    read_fn: Callable[[int, int], bytes],
    candidate: RecoveryCandidate,
    chunk_size: int = 64 * 1024,
) -> Iterator[bytes]:
    """Yield candidate file bytes in chunks across contiguous, multi-extent, or resident sources."""
    if candidate.size_bytes == 0:
        return

    if candidate.resident_mft_offset is not None:
        data = read_resident_bytes(read_fn, candidate)
        for off in range(0, len(data), chunk_size):
            yield data[off : off + chunk_size]
        return

    if candidate.data_extents:
        if candidate.ntfs_compression_unit > 0 and candidate.ntfs_cluster_size > 0:
            yield from iter_ntfs_compressed_extents(
                read_fn=read_fn,
                extents=candidate.data_extents,
                cluster_size=candidate.ntfs_cluster_size,
                cu_clusters=candidate.ntfs_compression_unit,
                real_size=candidate.size_bytes,
                initialized_size=candidate.ntfs_initialized_size,
                chunk_size=chunk_size,
            )
            return

        remaining = candidate.size_bytes
        for extent_offset, extent_len in candidate.data_extents:
            if remaining <= 0:
                break
            to_emit = min(remaining, extent_len)
            emitted = 0
            while emitted < to_emit:
                step = min(chunk_size, to_emit - emitted)
                if extent_offset < 0:
                    yield b"\x00" * step
                    emitted += step
                else:
                    chunk = read_fn(extent_offset + emitted, step)
                    if not chunk:
                        return
                    yield chunk
                    emitted += len(chunk)
            remaining -= to_emit
        return

    bytes_read = 0
    while bytes_read < candidate.size_bytes:
        to_read = min(chunk_size, candidate.size_bytes - bytes_read)
        chunk = read_fn(candidate.source_offset + bytes_read, to_read)
        if not chunk:
            return
        yield chunk
        bytes_read += len(chunk)


def read_candidate_preview_bytes(
    device: ReadOnlyBlockDevice,
    candidate: RecoveryCandidate,
    max_bytes: int,
) -> bytes:
    """Read up to `max_bytes` of a candidate for sandboxed preview using device.read_at."""
    limit = min(candidate.size_bytes, max_bytes)
    if limit <= 0:
        return b""

    buf = bytearray()
    chunk_size = min(64 * 1024, limit)
    for chunk in iter_candidate_chunks(device.read_at, candidate, chunk_size=chunk_size):
        need = limit - len(buf)
        if need <= 0:
            break
        buf.extend(chunk[:need])
        if len(buf) >= limit:
            break
    return bytes(buf[:limit])
