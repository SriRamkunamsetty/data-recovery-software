"""Safe exFAT directory traversal with cycle detection, depth limits, and entry-set reassembly."""

import logging
import struct
from collections.abc import Iterator
from dataclasses import dataclass

from recoverx.carving.scanner import CancellationToken
from recoverx.filesystems.exfat.entry import ExFatFileEntrySet
from recoverx.filesystems.exfat.vbr import ExFatVbr
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LocatedExFatEntry:
    """An exFAT file entry set associated with its parent directory path."""

    entry_set: ExFatFileEntrySet
    parent_path: str
    is_orphaned_cluster: bool = False

    @property
    def full_path(self) -> str:
        """Full relative path of the file or directory."""
        if not self.parent_path:
            return self.entry_set.filename
        return f"{self.parent_path}/{self.entry_set.filename}"


@dataclass(slots=True)
class ExFatSpecialRootEntries:
    """Special system structures discovered in the root directory."""

    volume_label: str = ""
    bitmap_first_cluster: int = 0
    bitmap_length_bytes: int = 0
    upcase_first_cluster: int = 0
    upcase_length_bytes: int = 0


class ExFatDirectoryWalker:
    """Traverses exFAT directory hierarchies safely with cycle detection and depth limits."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        vbr: ExFatVbr,
        max_depth: int = 64,
        max_entries: int = 100_000,
    ) -> None:
        self.reader = reader
        self.vbr = vbr
        self.max_depth = max_depth
        self.max_entries = max_entries
        self.visited_clusters: set[int] = set()
        self.special_root = ExFatSpecialRootEntries()
        self.total_entries_yielded = 0

    def walk_all_entries(
        self, cancellation_token: CancellationToken | None = None
    ) -> Iterator[LocatedExFatEntry]:
        """Walk root and subdirectories starting from vbr.root_cluster."""
        self.visited_clusters.clear()
        self.total_entries_yielded = 0

        yield from self._walk_directory_cluster_chain(
            start_cluster=self.vbr.root_cluster,
            parent_path="",
            depth=0,
            is_root=True,
            cancellation_token=cancellation_token,
        )

    def _walk_directory_cluster_chain(
        self,
        start_cluster: int,
        parent_path: str,
        depth: int,
        is_root: bool,
        cancellation_token: CancellationToken | None,
        no_fat_chain: bool = False,
    ) -> Iterator[LocatedExFatEntry]:
        """Traverse a directory represented as a cluster chain."""
        if depth > self.max_depth:
            logger.warning(
                "exFAT directory recursion exceeded max depth %d at %s", self.max_depth, parent_path
            )
            return

        curr_cluster = start_cluster
        subdirs_to_recurse: list[tuple[int, str, bool]] = []
        tail_buffer = b""
        hit_end_of_dir = False

        while self.vbr.is_valid_cluster_num(curr_cluster) and not hit_end_of_dir:
            if cancellation_token and cancellation_token.is_cancelled:
                return

            if curr_cluster in self.visited_clusters:
                logger.warning(
                    "Cycle detected in exFAT directory cluster chain at cluster %d",
                    curr_cluster,
                )
                break
            self.visited_clusters.add(curr_cluster)

            cluster_offset = self.vbr.cluster_to_byte_offset(curr_cluster)
            try:
                cluster_bytes = self.reader.read_at(cluster_offset, self.vbr.cluster_size_bytes)
            except Exception as e:
                logger.warning("Error reading exFAT directory cluster %d: %s", curr_cluster, e)
                break

            combined = tail_buffer + cluster_bytes
            tail_buffer = b""
            offset = 0
            buf_len = len(combined)

            while offset + 32 <= buf_len:
                if cancellation_token and cancellation_token.is_cancelled:
                    return
                if self.total_entries_yielded >= self.max_entries:
                    return

                entry_chunk = combined[offset : offset + 32]
                entry_type = entry_chunk[0]

                # 0x00 marks end of directory entries
                if entry_type == 0x00:
                    hit_end_of_dir = True
                    break

                # 1. Allocation Bitmap Entry (0x81)
                if entry_type == 0x81 and is_root:
                    (first_c,) = struct.unpack_from("<I", entry_chunk, 20)
                    (d_len,) = struct.unpack_from("<Q", entry_chunk, 24)
                    self.special_root.bitmap_first_cluster = first_c
                    self.special_root.bitmap_length_bytes = d_len
                    offset += 32
                    continue

                # 2. Up-case Table Entry (0x82)
                if entry_type == 0x82 and is_root:
                    (first_c,) = struct.unpack_from("<I", entry_chunk, 20)
                    (d_len,) = struct.unpack_from("<Q", entry_chunk, 24)
                    self.special_root.upcase_first_cluster = first_c
                    self.special_root.upcase_length_bytes = d_len
                    offset += 32
                    continue

                # 3. Volume Label Entry (0x83)
                if entry_type == 0x83 and is_root:
                    char_count = entry_chunk[1]
                    if char_count > 0:
                        raw_label = entry_chunk[2 : 2 + (char_count * 2)]
                        self.special_root.volume_label = raw_label.decode(
                            "utf-16-le", errors="replace"
                        )
                    offset += 32
                    continue

                # 4. File Entry Set (0x85 active or 0x05 deleted)
                if entry_type in (0x85, 0x05):
                    secondary_count = entry_chunk[1]
                    total_set_entries = 1 + secondary_count
                    set_bytes_len = total_set_entries * 32

                    if 2 <= secondary_count <= 20:
                        if offset + set_bytes_len <= buf_len:
                            set_entries = [
                                combined[offset + (i * 32) : offset + ((i + 1) * 32)]
                                for i in range(total_set_entries)
                            ]
                            parsed_set = ExFatFileEntrySet.parse_from_entries(set_entries)
                            if parsed_set is not None:
                                located = LocatedExFatEntry(
                                    entry_set=parsed_set, parent_path=parent_path
                                )
                                self.total_entries_yielded += 1
                                yield located

                                if (
                                    parsed_set.is_directory
                                    and not parsed_set.is_deleted
                                    and self.vbr.is_valid_cluster_num(parsed_set.first_cluster)
                                ):
                                    subdirs_to_recurse.append(
                                        (
                                            parsed_set.first_cluster,
                                            located.full_path,
                                            parsed_set.no_fat_chain,
                                        )
                                    )

                                offset += set_bytes_len
                                continue
                            offset += 32
                            continue

                        # Entry set spans across the cluster boundary: buffer tail for next cluster
                        if offset + 32 >= buf_len or combined[offset + 32] in (0xC0, 0x40):
                            tail_buffer = combined[offset:]
                            break

                # Skip unhandled entry
                offset += 32

            if hit_end_of_dir:
                break

            if no_fat_chain:
                curr_cluster += 1
                continue

            # In exFAT, read FAT table for next cluster pointer
            try:
                fat_entry_off = self.vbr.fat_byte_offset + (curr_cluster * 4)
                raw_next = self.reader.read_at(fat_entry_off, 4)
                (next_cluster,) = struct.unpack("<I", raw_next)
            except Exception:
                break

            if next_cluster >= 0xFFFFFFF8 or next_cluster < 2:
                break
            curr_cluster = next_cluster

        # Recurse into discovered subdirectories
        for sub_cluster, sub_path, sub_no_fat in subdirs_to_recurse:
            if cancellation_token and cancellation_token.is_cancelled:
                return
            yield from self._walk_directory_cluster_chain(
                start_cluster=sub_cluster,
                parent_path=sub_path,
                depth=depth + 1,
                is_root=False,
                cancellation_token=cancellation_token,
                no_fat_chain=sub_no_fat,
            )

    def scan_orphaned_entry_sets(
        self,
        cancellation_token: CancellationToken | None = None,
        max_clusters: int = 200_000,
    ) -> Iterator[LocatedExFatEntry]:
        """Scan unvisited clusters for surviving checksummed exFAT directory entry sets."""
        limit = min(self.vbr.cluster_count, max_clusters)
        clus_sz = self.vbr.cluster_size_bytes
        if clus_sz < 96 or limit <= 0:
            return

        skip_clusters = set(self.visited_clusters)
        if self.vbr.is_valid_cluster_num(self.special_root.bitmap_first_cluster):
            skip_clusters.add(self.special_root.bitmap_first_cluster)
        if self.vbr.is_valid_cluster_num(self.special_root.upcase_first_cluster):
            skip_clusters.add(self.special_root.upcase_first_cluster)

        clusters_per_chunk = max(1, (1024 * 1024) // clus_sz)
        idx = 0

        while idx < limit:
            if cancellation_token and cancellation_token.is_cancelled:
                return

            batch_count = min(clusters_per_chunk, limit - idx)
            first_clus = 2 + idx
            batch_off = self.vbr.cluster_to_byte_offset(first_clus)
            avail = self.reader.size_bytes - batch_off
            if avail < clus_sz:
                break
            max_fit = min(batch_count, avail // clus_sz)

            batch_buf: bytes | None = None
            try:
                batch_buf = self.reader.read_at(batch_off, max_fit * clus_sz)
            except Exception:
                batch_buf = None

            for local_i in range(max_fit):
                if cancellation_token and cancellation_token.is_cancelled:
                    return
                cluster_num = first_clus + local_i
                if cluster_num in skip_clusters:
                    continue

                if batch_buf is not None:
                    start = local_i * clus_sz
                    buf = batch_buf[start : start + clus_sz]
                else:
                    try:
                        buf = self.reader.read_at(
                            self.vbr.cluster_to_byte_offset(cluster_num), clus_sz
                        )
                    except Exception:
                        continue

                offset = 0
                buf_len = len(buf)
                lost_dir = f"LostDir_C{cluster_num}"
                while offset + 96 <= buf_len:
                    if self.total_entries_yielded >= self.max_entries:
                        return
                    entry_type = buf[offset]
                    if entry_type in (0x85, 0x05):
                        sec_count = buf[offset + 1]
                        total_entries = 1 + sec_count
                        set_len = total_entries * 32
                        if 2 <= sec_count <= 20 and offset + set_len <= buf_len:
                            next_type = buf[offset + 32]
                            third_type = buf[offset + 64]
                            if next_type in (0xC0, 0x40) and third_type in (0xC1, 0x41):
                                raw_set = [
                                    buf[offset + (i * 32) : offset + ((i + 1) * 32)]
                                    for i in range(total_entries)
                                ]
                                parsed = ExFatFileEntrySet.parse_from_entries(raw_set)
                                if parsed is not None and parsed.is_checksum_valid:
                                    self.total_entries_yielded += 1
                                    yield LocatedExFatEntry(
                                        entry_set=parsed,
                                        parent_path=lost_dir,
                                        is_orphaned_cluster=True,
                                    )
                                    offset += set_len
                                    continue
                    offset += 32

            idx += max_fit
