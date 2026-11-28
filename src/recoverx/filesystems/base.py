"""Abstract base classes, common exceptions, and shared extent helpers for filesystem parsers."""

import hashlib
from abc import ABC, abstractmethod
from bisect import bisect_right
from collections.abc import Sequence

from recoverx.carving.scanner import CancellationToken
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.device import DeviceIdentity, StorageDevice
from recoverx.domain.filesystem import FileSystemInfo
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice


class ExtentBlockDevice(ReadOnlyBlockDevice):
    """Read-only virtual block device backed by a sequence of (offset, length) disk extents.

    Extents with ``offset < 0`` represent sparse / uninitialized zero-filled regions.
    """

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        extents: Sequence[tuple[int, int]],
    ) -> None:
        self._reader = reader
        self._extents = [(off, ln) for off, ln in extents if ln > 0]
        self._starts: list[int] = []
        total = 0
        for _, ln in self._extents:
            self._starts.append(total)
            total += ln
        self._total_size = total
        self._closed = False

    @property
    def identity(self) -> DeviceIdentity:
        return self._reader.identity

    @property
    def device_info(self) -> StorageDevice:
        return self._reader.device_info

    @property
    def size_bytes(self) -> int:
        return self._total_size

    @property
    def logical_sector_size(self) -> int:
        return self._reader.logical_sector_size

    @property
    def is_closed(self) -> bool:
        return self._closed or self._reader.is_closed

    def close(self) -> None:
        # Never close the underlying block device owned by the caller.
        self._closed = True

    def read_at(self, offset: int, length: int) -> bytes:
        self.validate_bounds(offset, length)
        if length == 0:
            return b""

        idx = bisect_right(self._starts, offset) - 1
        out = bytearray()
        cursor = offset
        remaining = length

        while remaining > 0 and idx < len(self._extents):
            ext_off, ext_len = self._extents[idx]
            local_off = cursor - self._starts[idx]
            take = min(remaining, ext_len - local_off)
            if ext_off < 0:
                out.extend(b"\x00" * take)
            else:
                chunk = self._reader.read_at(ext_off + local_off, take)
                out.extend(chunk)
                if len(chunk) < take:
                    raise DeviceReadError(
                        f"Short read at extent offset {ext_off + local_off}: "
                        f"expected {take}, got {len(chunk)}"
                    )
            cursor += take
            remaining -= take
            idx += 1

        return bytes(out)


def stream_extents_sha256(
    reader: ReadOnlyBlockDevice,
    extents: Sequence[tuple[int, int]],
    chunk_size: int = 1024 * 1024,
) -> str:
    """Compute SHA-256 hex digest across disk extents in bounded-memory chunks."""
    hasher = hashlib.sha256()
    zero_block: bytes | None = None

    for ext_off, ext_len in extents:
        if ext_len <= 0:
            continue
        pos = 0
        while pos < ext_len:
            take = min(chunk_size, ext_len - pos)
            if ext_off < 0:
                if zero_block is None or len(zero_block) != take:
                    zero_block = b"\x00" * take
                hasher.update(zero_block)
            else:
                chunk = reader.read_at(ext_off + pos, take)
                if len(chunk) < take:
                    raise DeviceReadError(
                        f"Short read at offset {ext_off + pos}: expected {take}, got {len(chunk)}"
                    )
                hasher.update(chunk)
            pos += take

    return hasher.hexdigest()


class FileSystemError(Exception):
    """Base exception for filesystem parsing and metadata extraction errors."""


class CorruptedBootSectorError(FileSystemError):
    """Raised when a boot sector contains invalid signatures or corrupted BPB parameters."""


class CorruptedDirectoryError(FileSystemError):
    """Raised when a directory structure, table, or cluster chain is unparseable."""


class FileSystemParser(ABC):
    """Abstract interface for read-only filesystem metadata parsers."""

    @abstractmethod
    def detect(self, reader: ReadOnlyBlockDevice, base_offset: int = 0) -> bool:
        """Probe if this filesystem exists at the specified base offset.

        Args:
            reader: Read-only block device.
            base_offset: Starting byte offset of the partition/volume.

        Returns:
            True if valid boot parameters and signatures match this filesystem.
        """

    @abstractmethod
    def get_fs_info(
        self, reader: ReadOnlyBlockDevice, base_offset: int = 0
    ) -> FileSystemInfo | None:
        """Extract high-level filesystem geometry and metadata.

        Args:
            reader: Read-only block device.
            base_offset: Starting byte offset of the partition/volume.

        Returns:
            FileSystemInfo domain object or None if not recognized.
        """

    @abstractmethod
    def recover_candidates(
        self,
        reader: ReadOnlyBlockDevice,
        base_offset: int = 0,
        include_active: bool = False,
        cancellation_token: CancellationToken | None = None,
    ) -> list[RecoveryCandidate]:
        """Traverse directory metadata and return candidate files with factual statuses.

        Args:
            reader: Read-only block device.
            base_offset: Starting byte offset of the partition/volume.
            include_active: If True, include active (non-deleted) files in results.
            cancellation_token: Optional token for aborting directory walk.

        Returns:
            List of RecoveryCandidate objects located via filesystem metadata.
        """
