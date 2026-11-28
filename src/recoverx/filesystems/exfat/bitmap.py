"""exFAT Allocation Bitmap reader and cluster allocation status evaluator."""

from recoverx.filesystems.exfat.vbr import ExFatFatReader, ExFatVbr
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice


class ExFatAllocationBitmap:
    """Reads and evaluates cluster allocation bits from the exFAT Allocation Bitmap."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        vbr: ExFatVbr,
        bitmap_first_cluster: int,
        bitmap_length_bytes: int,
        fat_reader: ExFatFatReader | None = None,
    ) -> None:
        self.reader = reader
        self.vbr = vbr
        self.first_cluster = bitmap_first_cluster
        self.length_bytes = bitmap_length_bytes
        self._cluster_chain: list[int] = []

        if self.length_bytes > 0 and self.vbr.is_valid_cluster_num(self.first_cluster):
            clusters_needed = (
                self.length_bytes + self.vbr.cluster_size_bytes - 1
            ) // self.vbr.cluster_size_bytes
            if clusters_needed <= 1:
                self._cluster_chain = [self.first_cluster]
            else:
                fat = fat_reader or ExFatFatReader(reader=reader, vbr=vbr)
                chain, is_complete = fat.get_cluster_chain(
                    self.first_cluster, max_clusters=clusters_needed
                )
                if len(chain) == clusters_needed or (is_complete and len(chain) > 1):
                    self._cluster_chain = chain
                else:
                    # Fallback to contiguous if FAT was not populated for $Bitmap
                    self._cluster_chain = [
                        self.first_cluster + i
                        for i in range(clusters_needed)
                        if self.vbr.is_valid_cluster_num(self.first_cluster + i)
                    ]

        # Read the entire bitmap if <= 16 MiB
        self._bitmap_bytes: bytes = b""
        if self.length_bytes <= 16 * 1024 * 1024 and self._cluster_chain:
            try:
                buf = bytearray()
                remaining = self.length_bytes
                for clus in self._cluster_chain:
                    if remaining <= 0:
                        break
                    take = min(remaining, self.vbr.cluster_size_bytes)
                    clus_off = self.vbr.cluster_to_byte_offset(clus)
                    chunk = self.reader.read_at(clus_off, take)
                    buf.extend(chunk)
                    remaining -= len(chunk)
                self._bitmap_bytes = bytes(buf)
            except Exception:
                self._bitmap_bytes = b""

    def is_cluster_allocated(self, cluster_num: int) -> bool:
        """Return True if cluster_num is allocated (bit == 1), False if free (bit == 0)."""
        if not self.vbr.is_valid_cluster_num(cluster_num):
            return True  # Out-of-bounds clusters are treated as allocated/unavailable

        bit_index = cluster_num - 2
        byte_index = bit_index // 8
        bit_offset = bit_index % 8

        if byte_index >= len(self._bitmap_bytes):
            # If bitmap was not cached, read the specific byte from disk via cluster chain
            cluster_idx = byte_index // self.vbr.cluster_size_bytes
            in_cluster_off = byte_index % self.vbr.cluster_size_bytes
            if cluster_idx >= len(self._cluster_chain):
                return True
            try:
                clus_offset = self.vbr.cluster_to_byte_offset(self._cluster_chain[cluster_idx])
                byte_val = self.reader.read_at(clus_offset + in_cluster_off, 1)[0]
                return bool((byte_val >> bit_offset) & 1)
            except Exception:
                return True

        return bool((self._bitmap_bytes[byte_index] >> bit_offset) & 1)

    def is_cluster_free(self, cluster_num: int) -> bool:
        """Return True if cluster_num is unallocated/free (bit == 0)."""
        return not self.is_cluster_allocated(cluster_num)

    def count_free_clusters(self) -> int:
        """Count total free clusters across the exFAT cluster heap."""
        total = self.vbr.cluster_count
        if total <= 0 or not self._bitmap_bytes:
            return 0

        full_bytes = total // 8
        rem_bits = total % 8
        avail_full = min(full_bytes, len(self._bitmap_bytes))
        allocated = int.from_bytes(self._bitmap_bytes[:avail_full], "little").bit_count()

        if rem_bits > 0 and avail_full < len(self._bitmap_bytes) and avail_full == full_bytes:
            mask = (1 << rem_bits) - 1
            allocated += (self._bitmap_bytes[avail_full] & mask).bit_count()

        # Any bits beyond readable bitmap are conservatively treated as allocated
        readable_bits = min(total, len(self._bitmap_bytes) * 8)
        allocated += total - readable_bits
        return max(0, min(total, total - allocated))

    def check_contiguous_chain(self, first_cluster: int, count: int) -> tuple[bool, list[int]]:
        """Verify that every cluster in [first_cluster, first_cluster + count) is unallocated.

        Returns:
            Tuple of (all_free, allocated_clusters).
        """
        if count <= 0:
            return True, []

        allocated: list[int] = []
        for c in range(first_cluster, first_cluster + count):
            if not self.vbr.is_valid_cluster_num(c) or self.is_cluster_allocated(c):
                allocated.append(c)

        return (len(allocated) == 0, allocated)

    def check_cluster_list_unallocated(self, clusters: list[int]) -> tuple[bool, list[int]]:
        """Verify that every cluster in ``clusters`` is unallocated in the Allocation Bitmap."""
        allocated: list[int] = []
        for c in clusters:
            if not self.vbr.is_valid_cluster_num(c) or self.is_cluster_allocated(c):
                allocated.append(c)
        return (len(allocated) == 0, allocated)
