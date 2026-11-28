"""NTFS resident and non-resident data stream extractor."""

import hashlib
from collections.abc import Iterator, Sequence

from recoverx.domain.device import DeviceIdentity, StorageDevice
from recoverx.filesystems.ntfs.attributes import (
    NtfsNonResidentAttribute,
    NtfsResidentAttribute,
)
from recoverx.filesystems.ntfs.boot import NtfsBootSector
from recoverx.filesystems.ntfs.lznt1 import (
    Lznt1DecompressionError,
    decode_compression_unit,
    iter_ntfs_compressed_extents,
    split_extents_into_compression_units,
)
from recoverx.filesystems.ntfs.mft_record import MftRecord
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)

_MAX_NTFS_COMPRESSION_UNIT_SHIFT = 16


class CompressedNtfsBlockDevice(ReadOnlyBlockDevice):
    """Read-only virtual block device exposing decompressed NTFS LZNT1 stream bytes."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        extents: Sequence[tuple[int, int]],
        cluster_size: int,
        cu_clusters: int,
        real_size: int,
        initialized_size: int | None = None,
    ) -> None:
        if cluster_size <= 0 or cu_clusters <= 0:
            raise Lznt1DecompressionError(
                f"Invalid NTFS compression geometry: cluster_size={cluster_size}, cu={cu_clusters}"
            )
        self._reader = reader
        self._cu_bytes = cluster_size * cu_clusters
        self._cu_list = split_extents_into_compression_units(extents, self._cu_bytes)
        self._real_size = max(0, real_size)
        self._init_limit = (
            self._real_size
            if initialized_size is None
            else min(self._real_size, max(0, initialized_size))
        )
        self._cached_cu_idx = -1
        self._cached_cu_data = b""
        self._closed = False

    @property
    def identity(self) -> DeviceIdentity:
        return self._reader.identity

    @property
    def device_info(self) -> StorageDevice:
        return self._reader.device_info

    @property
    def size_bytes(self) -> int:
        return self._real_size

    @property
    def logical_sector_size(self) -> int:
        return self._reader.logical_sector_size

    @property
    def is_closed(self) -> bool:
        return self._closed or self._reader.is_closed

    def close(self) -> None:
        self._closed = True

    def _safe_read(self, offset: int, length: int) -> bytes:
        try:
            return self._reader.read_at(offset, length)
        except (DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
            return b""

    def read_at(self, offset: int, length: int) -> bytes:
        self.validate_bounds(offset, length)
        if length == 0:
            return b""

        out = bytearray()
        cursor = offset
        remaining = length

        while remaining > 0:
            if cursor >= self._init_limit:
                out.extend(b"\x00" * remaining)
                break

            cu_idx = cursor // self._cu_bytes
            local_off = cursor % self._cu_bytes
            cu_end = min(self._init_limit, (cu_idx + 1) * self._cu_bytes)
            take = min(remaining, cu_end - cursor)

            if cu_idx != self._cached_cu_idx:
                if cu_idx >= len(self._cu_list):
                    raise DeviceReadError(f"Missing NTFS compression unit {cu_idx}")
                target_cu_out = min(self._cu_bytes, self._init_limit - cu_idx * self._cu_bytes)
                try:
                    cu_data = decode_compression_unit(
                        self._safe_read, self._cu_list[cu_idx], target_cu_out
                    )
                except Lznt1DecompressionError as exc:
                    raise DeviceReadError(f"LZNT1 decompression error: {exc}") from exc
                if cu_data is None or len(cu_data) < target_cu_out:
                    raise DeviceReadError(f"Truncated NTFS compression unit {cu_idx}")
                self._cached_cu_idx = cu_idx
                self._cached_cu_data = cu_data

            out.extend(self._cached_cu_data[local_off : local_off + take])
            cursor += take
            remaining -= take

        return bytes(out)


class NtfsDataStreamReader:
    """Reads file content from resident or non-resident NTFS $DATA attributes."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        boot_sector: NtfsBootSector,
    ) -> None:
        self.reader = reader
        self.boot_sector = boot_sector
        self.cluster_size = boot_sector.cluster_size

    def _safe_read_at(self, offset: int, length: int) -> bytes:
        try:
            return self.reader.read_at(offset, length)
        except (DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
            return b""

    def compression_unit_clusters(self, record: MftRecord) -> int:
        """Return the NTFS compression unit cluster count (e.g. 16) for a compressed record."""
        cu_shift = record.compression_unit_shift
        if cu_shift == 0:
            cu_shift = 4
        if cu_shift > _MAX_NTFS_COMPRESSION_UNIT_SHIFT:
            raise Lznt1DecompressionError(f"Unsupported NTFS compression unit shift: {cu_shift}")
        return 1 << cu_shift

    def build_data_extents(self, record: MftRecord) -> tuple[tuple[int, int], ...]:
        """Build (offset, length) disk extents for a non-resident $DATA attribute.

        For uncompressed files, honors ``initialized_size`` by emitting a ``(-1, tail)``
        zero-fill extent for ``[initialized_size, real_size)``.
        For LZNT1-compressed files, returns full cluster-aligned run extents so each
        compression unit preserves its trailing sparse cluster markers.
        """
        attr = record.data_attribute
        if not isinstance(attr, NtfsNonResidentAttribute) or attr.real_size <= 0:
            return ()

        if record.is_compressed:
            comp_extents: list[tuple[int, int]] = []
            for run in attr.data_runs:
                if run.cluster_count <= 0:
                    continue
                run_off = -1 if run.is_sparse else self.boot_sector.lcn_to_byte_offset(run.lcn)
                comp_extents.append((run_off, run.cluster_count * self.cluster_size))
            return tuple(comp_extents)

        file_size = attr.real_size
        init_limit = min(attr.initialized_size, file_size)
        extents_list: list[tuple[int, int]] = []
        remaining_init = init_limit

        for run in attr.data_runs:
            if remaining_init <= 0:
                break
            run_len = min(remaining_init, run.cluster_count * self.cluster_size)
            run_off = -1 if run.is_sparse else self.boot_sector.lcn_to_byte_offset(run.lcn)
            extents_list.append((run_off, run_len))
            remaining_init -= run_len

        uninitialized_tail = file_size - init_limit
        if uninitialized_tail > 0 and remaining_init == 0:
            extents_list.append((-1, uninitialized_tail))

        return tuple(extents_list)

    def iter_stream_chunks(
        self,
        record: MftRecord,
        chunk_size: int = 1024 * 1024,
        max_bytes: int | None = None,
    ) -> Iterator[bytes]:
        """Stream resident or non-resident $DATA bytes in bounded-memory chunks."""
        attr = record.data_attribute
        if attr is None:
            return

        if isinstance(attr, NtfsResidentAttribute):
            val_len = min(attr.value_length, len(attr.data))
            if max_bytes is not None:
                val_len = min(val_len, max_bytes)
            for off in range(0, val_len, chunk_size):
                yield attr.data[off : off + chunk_size]
            return

        if isinstance(attr, NtfsNonResidentAttribute):
            if attr.real_size <= 0 or not attr.data_runs:
                return

            if record.is_compressed:
                cu_clusters = self.compression_unit_clusters(record)
                extents = self.build_data_extents(record)
                yield from iter_ntfs_compressed_extents(
                    read_fn=self._safe_read_at,
                    extents=extents,
                    cluster_size=self.cluster_size,
                    cu_clusters=cu_clusters,
                    real_size=attr.real_size,
                    initialized_size=attr.initialized_size,
                    chunk_size=chunk_size,
                    max_bytes=max_bytes,
                )
                return

            target_len = attr.real_size if max_bytes is None else min(attr.real_size, max_bytes)
            init_target = min(attr.initialized_size, target_len)
            bytes_left = init_target
            emitted = 0
            read_aborted = False

            for run in attr.data_runs:
                if bytes_left <= 0:
                    break

                run_total_bytes = run.cluster_count * self.cluster_size
                run_need = min(bytes_left, run_total_bytes)
                pos = 0

                while pos < run_need:
                    step = min(chunk_size, run_need - pos)
                    if run.is_sparse:
                        yield b"\x00" * step
                        pos += step
                        bytes_left -= step
                        emitted += step
                    else:
                        lcn_offset = self.boot_sector.lcn_to_byte_offset(run.lcn) + pos
                        try:
                            chunk = self.reader.read_at(lcn_offset, step)
                            if not chunk:
                                read_aborted = True
                                break
                            yield chunk
                            got = len(chunk)
                            pos += got
                            bytes_left -= got
                            emitted += got
                            if got < step:
                                read_aborted = True
                                break
                        except (
                            DeviceReadError,
                            DeviceOutOfBoundsError,
                            DeviceClosedError,
                        ):
                            read_aborted = True
                            break

                if read_aborted:
                    break

            if not read_aborted and emitted < target_len:
                zero_rem = target_len - emitted
                while zero_rem > 0:
                    step = min(chunk_size, zero_rem)
                    yield b"\x00" * step
                    zero_rem -= step

    def compute_stream_sha256(self, record: MftRecord) -> str | None:
        """Compute exact SHA-256 hex digest over the full stream without >1 MiB RAM caching."""
        attr = record.data_attribute
        if attr is None:
            return hashlib.sha256(b"").hexdigest()
        if isinstance(attr, NtfsResidentAttribute):
            val_len = min(attr.value_length, len(attr.data))
            return hashlib.sha256(attr.data[:val_len]).hexdigest()
        if isinstance(attr, NtfsNonResidentAttribute):
            if attr.real_size <= 0:
                return hashlib.sha256(b"").hexdigest()
            if not attr.data_runs:
                return None
            hasher = hashlib.sha256()
            total_hashed = 0
            try:
                for chunk in self.iter_stream_chunks(record, chunk_size=1024 * 1024):
                    hasher.update(chunk)
                    total_hashed += len(chunk)
            except (
                Lznt1DecompressionError,
                DeviceReadError,
                DeviceOutOfBoundsError,
                DeviceClosedError,
            ):
                return None
            if total_hashed < attr.real_size:
                return None
            return hasher.hexdigest()
        return None

    def read_stream_bytes(
        self,
        record: MftRecord,
        max_bytes: int = 100 * 1024 * 1024,  # 100 MiB safety cap
    ) -> tuple[bytes, int]:
        """Extract bytes and starting disk offset for an MFT record's primary data stream.

        Args:
            record: Target MFT record.
            max_bytes: Safety cap to prevent memory exhaustion on enormous files.

        Returns:
            Tuple of (file_content_bytes: bytes, starting_disk_offset: int).
        """
        attr = record.data_attribute
        if attr is None:
            return b"", self.boot_sector.base_offset

        # 1. Resident Stream: data is stored directly in the MFT record
        if isinstance(attr, NtfsResidentAttribute):
            val_len = min(attr.value_length, len(attr.data), max_bytes)
            return attr.data[:val_len], self.boot_sector.base_offset

        # 2. Non-Resident Stream: data is allocated across cluster runs
        if isinstance(attr, NtfsNonResidentAttribute):
            first_offset = self.boot_sector.base_offset
            if attr.data_runs and not attr.data_runs[0].is_sparse:
                first_offset = self.boot_sector.lcn_to_byte_offset(attr.data_runs[0].lcn)

            target_len = min(attr.real_size, max_bytes)
            if target_len <= 0 or not attr.data_runs:
                return b"", first_offset

            buf = bytearray()
            for chunk in self.iter_stream_chunks(
                record, chunk_size=1024 * 1024, max_bytes=max_bytes
            ):
                buf.extend(chunk)
            return bytes(buf), first_offset

        return b"", self.boot_sector.base_offset
