"""FAT table reader and allocation state evaluator for FAT12, FAT16, and FAT32."""

import struct

from recoverx.config import AppConfig
from recoverx.domain.enums import FileSystemType
from recoverx.filesystems.fat.bpb import FatBpb
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice


def clusters_to_extents(
    clusters: list[int],
    bpb: FatBpb,
    file_size: int | None = None,
) -> tuple[tuple[int, int], ...]:
    """Coalesce an ordered list of cluster numbers into contiguous (offset, length) byte extents."""
    if not clusters:
        return ()
    if file_size is not None and file_size <= 0:
        return ()

    cluster_size = bpb.cluster_size_bytes
    remaining = file_size
    extents: list[tuple[int, int]] = []

    run_start: int | None = None
    run_prev: int | None = None
    run_clusters = 0

    def _flush_run() -> None:
        nonlocal remaining
        if run_start is None or run_clusters <= 0:
            return
        run_bytes = run_clusters * cluster_size
        if remaining is not None:
            if remaining <= 0:
                return
            run_bytes = min(run_bytes, remaining)
            remaining -= run_bytes
        extents.append((bpb.cluster_to_byte_offset(run_start), run_bytes))

    for cluster_num in clusters:
        if not bpb.is_valid_cluster_num(cluster_num):
            break
        if run_start is None:
            run_start = cluster_num
            run_prev = cluster_num
            run_clusters = 1
        elif run_prev is not None and cluster_num == run_prev + 1:
            run_prev = cluster_num
            run_clusters += 1
        else:
            _flush_run()
            if remaining is not None and remaining <= 0:
                run_start = None
                break
            run_start = cluster_num
            run_prev = cluster_num
            run_clusters = 1

    _flush_run()
    return tuple(extents)


class FatTableReader:
    """Reads and decodes cluster allocation entries from the on-disk FAT table."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        fat_offset_bytes: int,
        fat_size_bytes: int,
        filesystem_type: FileSystemType,
        total_clusters: int,
        max_chain_length: int | None = None,
        fat_index: int = 0,
    ) -> None:
        self.reader = reader
        self.fat_offset = fat_offset_bytes
        self.fat_size = fat_size_bytes
        self.fs_type = filesystem_type
        self.total_clusters = total_clusters
        self.fat_index = fat_index
        self.max_chain_length = (
            max_chain_length if max_chain_length is not None else AppConfig().max_fat_chain_length
        )

        # Cache FAT table in memory if it is small (<= 16 MiB)
        self._cached_fat: bytes | None = None
        self.read_failed = False
        if self.fat_size <= 0:
            self.read_failed = True
        elif self.fat_size <= 16 * 1024 * 1024:
            try:
                self._cached_fat = self.reader.read_at(self.fat_offset, self.fat_size)
                if len(self._cached_fat) < self.fat_size:
                    self.read_failed = True
            except Exception:
                self._cached_fat = None
                self.read_failed = True

    @classmethod
    def from_bpb(
        cls,
        reader: ReadOnlyBlockDevice,
        bpb: FatBpb,
        fat_index: int = 0,
        max_chain_length: int | None = None,
    ) -> "FatTableReader":
        """Construct a FatTableReader for a specific FAT copy from a parsed FatBpb."""
        return cls(
            reader=reader,
            fat_offset_bytes=bpb.fat_offset_bytes(fat_index),
            fat_size_bytes=bpb.sectors_per_fat * bpb.bytes_per_sector,
            filesystem_type=bpb.filesystem_type,
            total_clusters=bpb.total_clusters,
            max_chain_length=max_chain_length,
            fat_index=fat_index,
        )

    def is_all_zeros(self) -> bool:
        """Return True if the entire FAT table reads as zero bytes."""
        if self.read_failed or self.fat_size <= 0:
            return False
        if self._cached_fat is not None:
            return not any(self._cached_fat)
        chunk_size = 1024 * 1024
        pos = 0
        while pos < self.fat_size:
            take = min(chunk_size, self.fat_size - pos)
            try:
                chunk = self.reader.read_at(self.fat_offset + pos, take)
            except Exception:
                return False
            if any(chunk):
                return False
            pos += take
        return True

    def _read_fat_bytes(self, offset_in_fat: int, length: int) -> bytes:
        """Read bytes from the FAT table either from cache or disk."""
        if self._cached_fat is not None:
            return self._cached_fat[offset_in_fat : offset_in_fat + length]
        return self.reader.read_at(self.fat_offset + offset_in_fat, length)

    def get_cluster_value(self, cluster_num: int) -> int:
        """Retrieve the raw next-cluster pointer or status value for cluster_num.

        Returns 0 for free/unallocated clusters.
        """
        if cluster_num < 2 or cluster_num >= 2 + self.total_clusters:
            raise ValueError(
                f"Cluster {cluster_num} out of valid bounds [2, {2 + self.total_clusters - 1}]"
            )

        if self.fs_type == FileSystemType.FAT12:
            # 12 bits per entry: offset = (cluster * 3) // 2
            offset = (cluster_num * 3) // 2
            raw = self._read_fat_bytes(offset, 2)
            (word,) = struct.unpack("<H", raw)
            if cluster_num % 2 == 0:
                return int(word & 0x0FFF)
            return int((word >> 4) & 0x0FFF)

        if self.fs_type == FileSystemType.FAT16:
            # 16 bits per entry: offset = cluster * 2
            offset = cluster_num * 2
            raw = self._read_fat_bytes(offset, 2)
            (word,) = struct.unpack("<H", raw)
            return int(word)

        if self.fs_type == FileSystemType.FAT32:
            # 32 bits per entry: offset = cluster * 4; lower 28 bits used
            offset = cluster_num * 4
            raw = self._read_fat_bytes(offset, 4)
            (dword,) = struct.unpack("<I", raw)
            return int(dword & 0x0FFFFFFF)

        raise ValueError(f"Unsupported FAT filesystem type: {self.fs_type}")

    def is_cluster_free(self, cluster_num: int) -> bool:
        """Return True if cluster_num is unallocated (entry == 0)."""
        try:
            return self.get_cluster_value(cluster_num) == 0
        except ValueError:
            return False

    def is_end_of_chain(self, cluster_value: int) -> bool:
        """Return True if cluster_value represents an End-Of-Chain (EOC) marker."""
        if self.fs_type == FileSystemType.FAT12:
            return cluster_value >= 0x0FF8
        if self.fs_type == FileSystemType.FAT16:
            return cluster_value >= 0xFFF8
        if self.fs_type == FileSystemType.FAT32:
            return cluster_value >= 0x0FFFFFF8
        return False

    def is_bad_cluster(self, cluster_value: int) -> bool:
        """Return True if cluster_value represents a hardware bad-cluster marker."""
        if self.fs_type == FileSystemType.FAT12:
            return cluster_value == 0x0FF7
        if self.fs_type == FileSystemType.FAT16:
            return cluster_value == 0xFFF7
        if self.fs_type == FileSystemType.FAT32:
            return cluster_value == 0x0FFFFFF7
        return False

    def get_cluster_chain(
        self,
        start_cluster: int,
        max_clusters: int | None = None,
    ) -> tuple[list[int], bool]:
        """Follow a FAT cluster chain starting at start_cluster.

        Returns:
            Tuple of (ordered cluster numbers, reached_clean_eoc).
        """
        if start_cluster < 2 or start_cluster >= 2 + self.total_clusters:
            return [], False

        limit = max_clusters if max_clusters is not None else self.max_chain_length
        if limit <= 0:
            return [], False

        clusters: list[int] = []
        visited: set[int] = set()
        curr = start_cluster

        while len(clusters) < limit:
            if curr < 2 or curr >= 2 + self.total_clusters or curr in visited:
                return clusters, False
            visited.add(curr)
            clusters.append(curr)

            try:
                next_val = self.get_cluster_value(curr)
            except Exception:
                return clusters, False

            if self.is_end_of_chain(next_val):
                return clusters, True
            if self.is_bad_cluster(next_val) or next_val == 0:
                return clusters, False
            curr = next_val

        return clusters, False

    @staticmethod
    def clusters_to_extents(
        clusters: list[int],
        bpb: FatBpb,
        file_size: int | None = None,
    ) -> tuple[tuple[int, int], ...]:
        """Coalesce an ordered cluster list into contiguous (offset, length) byte extents."""
        return clusters_to_extents(clusters, bpb, file_size=file_size)

    def count_free_clusters(self) -> int:
        """Count free (zero) entries across all valid data clusters [2 .. total_clusters + 1]."""
        if self.read_failed or self.total_clusters <= 0:
            return 0

        if self.fs_type == FileSystemType.FAT12:
            free_count = 0
            for c in range(2, 2 + self.total_clusters):
                try:
                    if self.get_cluster_value(c) == 0:
                        free_count += 1
                except Exception:
                    break
            return free_count

        entry_size = 2 if self.fs_type == FileSystemType.FAT16 else 4
        start_byte = 2 * entry_size
        needed_bytes = self.total_clusters * entry_size
        if start_byte + needed_bytes > self.fat_size:
            max_count = max(0, (self.fat_size - start_byte) // entry_size)
        else:
            max_count = self.total_clusters

        if max_count <= 0:
            return 0

        free_count = 0
        if self._cached_fat is not None:
            buf = self._cached_fat[start_byte : start_byte + max_count * entry_size]
            if self.fs_type == FileSystemType.FAT16:
                free_count = sum(1 for (v,) in struct.iter_unpack("<H", buf) if v == 0)
            else:
                free_count = sum(
                    1 for (v,) in struct.iter_unpack("<I", buf) if (v & 0x0FFFFFFF) == 0
                )
            return min(free_count, self.total_clusters)

        # Uncached streaming count in 1 MiB cluster-aligned chunks
        chunk_bytes = 1024 * 1024
        pos = 0
        total_bytes = max_count * entry_size
        while pos < total_bytes:
            take = min(chunk_bytes, total_bytes - pos)
            try:
                buf = self.reader.read_at(self.fat_offset + start_byte + pos, take)
            except Exception:
                break
            usable = (len(buf) // entry_size) * entry_size
            if usable <= 0:
                break
            view = memoryview(buf)[:usable]
            if self.fs_type == FileSystemType.FAT16:
                free_count += sum(1 for (v,) in struct.iter_unpack("<H", view) if v == 0)
            else:
                free_count += sum(
                    1 for (v,) in struct.iter_unpack("<I", view) if (v & 0x0FFFFFFF) == 0
                )
            pos += usable

        return min(free_count, self.total_clusters)

    def check_contiguous_chain(self, start_cluster: int, count: int) -> tuple[bool, list[int]]:
        """Verify the contiguous-cluster assumption for a deleted file.

        Args:
            start_cluster: First cluster of the deleted file.
            count: Number of clusters needed to store the file.

        Returns:
            Tuple of (all_free, allocated_or_bad_clusters).
            If all_free is True, every cluster in [start_cluster, start_cluster + count)
            is unallocated (0 in the FAT).
        """
        if count <= 0:
            return True, []
        if count > self.max_chain_length:
            return False, [-1]

        allocated: list[int] = []
        for c in range(start_cluster, start_cluster + count):
            if c < 2 or c >= 2 + self.total_clusters:
                allocated.append(c)
                continue
            val = self.get_cluster_value(c)
            if val != 0:
                allocated.append(c)

        return (len(allocated) == 0, allocated)
