"""Read-only ext4 Block Group Descriptor Table, block bitmap, inode, and extent-tree parser."""

import struct
from collections.abc import Sequence
from dataclasses import dataclass

from recoverx.config import AppConfig
from recoverx.filesystems.base import CorruptedBootSectorError
from recoverx.filesystems.ext4.superblock import Ext4Superblock
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)

EXT4_EXTENTS_FL = 0x00080000
EXT4_INLINE_DATA_FL = 0x10000000

EXT4_EXTENT_MAGIC = 0xF30A
EXT4_EXTENT_UNWRITTEN_LIMIT = 32768
EXT4_MAX_EXTENT_DEPTH = 5

S_IFMT = 0xF000
S_IFDIR = 0x4000
S_IFREG = 0x8000
S_IFLNK = 0xA000


@dataclass(frozen=True)
class BlockGroupDescriptor:
    """Parsed ext2/ext3/ext4 Block Group Descriptor entry."""

    group_index: int
    block_bitmap_block: int
    inode_bitmap_block: int
    inode_table_block: int
    free_blocks_count: int
    free_inodes_count: int
    used_dirs_count: int
    flags: int


class Ext4GroupDescriptorTable:
    """Reader and index for the Block Group Descriptor Table (BGDT)."""

    def __init__(self, descriptors: Sequence[BlockGroupDescriptor]) -> None:
        self._descriptors = list(descriptors)

    def __len__(self) -> int:
        return len(self._descriptors)

    def get(self, group_index: int) -> BlockGroupDescriptor | None:
        """Return descriptor for `group_index`, or None if out of bounds."""
        if 0 <= group_index < len(self._descriptors):
            return self._descriptors[group_index]
        return None

    @classmethod
    def _parse_buffer(
        cls,
        raw: bytes,
        group_count: int,
        desc_size: int,
        is_64bit: bool,
    ) -> list[BlockGroupDescriptor]:
        descriptors: list[BlockGroupDescriptor] = []
        for idx in range(group_count):
            off = idx * desc_size
            if off + 32 > len(raw):
                break
            (
                bb_lo,
                ib_lo,
                it_lo,
                fb_lo,
                fi_lo,
                ud_lo,
                flags,
            ) = struct.unpack_from("<IIIHHHH", raw, off)

            if is_64bit and desc_size >= 64 and off + 64 <= len(raw):
                bb_hi, ib_hi, it_hi, fb_hi, fi_hi, ud_hi = struct.unpack_from(
                    "<IIIHHH", raw, off + 0x20
                )
                block_bitmap = bb_lo | (bb_hi << 32)
                inode_bitmap = ib_lo | (ib_hi << 32)
                inode_table = it_lo | (it_hi << 32)
                free_blocks = fb_lo | (fb_hi << 16)
                free_inodes = fi_lo | (fi_hi << 16)
                used_dirs = ud_lo | (ud_hi << 16)
            else:
                block_bitmap = bb_lo
                inode_bitmap = ib_lo
                inode_table = it_lo
                free_blocks = fb_lo
                free_inodes = fi_lo
                used_dirs = ud_lo

            descriptors.append(
                BlockGroupDescriptor(
                    group_index=idx,
                    block_bitmap_block=block_bitmap,
                    inode_bitmap_block=inode_bitmap,
                    inode_table_block=inode_table,
                    free_blocks_count=free_blocks,
                    free_inodes_count=free_inodes,
                    used_dirs_count=used_dirs,
                    flags=flags,
                )
            )
        return descriptors

    @classmethod
    def from_reader(
        cls, reader: ReadOnlyBlockDevice, sb: Ext4Superblock
    ) -> "Ext4GroupDescriptorTable":
        """Read BGDT immediately following the superblock (with backup/primary fallback)."""
        table_bytes = sb.group_count * sb.desc_size
        candidate_blocks = [sb.gdt_start_block]
        primary_gdt = sb.first_data_block + 1
        if primary_gdt not in candidate_blocks:
            candidate_blocks.append(primary_gdt)

        for gdt_block in candidate_blocks:
            byte_off = sb.block_to_byte_offset(gdt_block)
            if byte_off < 0 or byte_off + 32 > reader.size_bytes:
                continue
            to_read = min(table_bytes, reader.size_bytes - byte_off)
            try:
                raw = reader.read_at(byte_off, to_read)
            except (DeviceReadError, DeviceOutOfBoundsError):
                continue
            except DeviceClosedError as exc:
                raise CorruptedBootSectorError(f"Device closed while reading BGDT: {exc}") from exc

            descs = cls._parse_buffer(raw, sb.group_count, sb.desc_size, sb.is_64bit)
            if descs and descs[0].inode_table_block > 0:
                return cls(descs)

        raise CorruptedBootSectorError("Unable to read valid ext4 Block Group Descriptor Table")


class Ext4BlockBitmap:
    """Cached reader for per-group ext4 block allocation bitmaps."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        sb: Ext4Superblock,
        bgdt: Ext4GroupDescriptorTable,
    ) -> None:
        self._reader = reader
        self._sb = sb
        self._bgdt = bgdt
        self._cache: dict[int, bytes | None] = {}

    def _load_group_bitmap(self, group_index: int) -> bytes | None:
        if group_index in self._cache:
            return self._cache[group_index]

        bgd = self._bgdt.get(group_index)
        if bgd is None or bgd.block_bitmap_block <= 0:
            self._cache[group_index] = None
            return None

        off = self._sb.block_to_byte_offset(bgd.block_bitmap_block)
        if off < 0 or off + self._sb.block_size > self._reader.size_bytes:
            self._cache[group_index] = None
            return None

        try:
            data = self._reader.read_at(off, self._sb.block_size)
        except (DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
            self._cache[group_index] = None
            return None

        self._cache[group_index] = data
        return data

    def is_block_allocated(self, block_num: int) -> bool | None:
        """Return True if block is marked allocated (1), False if free (0), None if unreadable."""
        if block_num < self._sb.first_data_block or block_num >= self._sb.total_blocks:
            return None
        rel_block = block_num - self._sb.first_data_block
        group = rel_block // self._sb.blocks_per_group
        bit_index = rel_block % self._sb.blocks_per_group

        bitmap = self._load_group_bitmap(group)
        if bitmap is None:
            return None

        byte_idx = bit_index // 8
        if byte_idx >= len(bitmap):
            return None
        return bool(bitmap[byte_idx] & (1 << (bit_index % 8)))

    def are_blocks_unallocated(
        self, block_ranges: Sequence[tuple[int, int]]
    ) -> tuple[bool, int | None]:
        """Check whether all blocks in `block_ranges` are free in the block bitmap."""
        for start_block, count in block_ranges:
            if count <= 0:
                continue
            for blk in range(start_block, start_block + count):
                if self.is_block_allocated(blk) is True:
                    return False, blk
        return True, None


@dataclass(frozen=True)
class Ext4Extent:
    """Single leaf extent from an ext4 extent tree."""

    logical_block: int
    length_blocks: int
    physical_block: int
    is_unwritten: bool = False


@dataclass(frozen=True)
class Ext4Inode:
    """Parsed ext2/ext3/ext4 inode structure."""

    inode_num: int
    mode: int
    uid: int
    gid: int
    size_bytes: int
    atime: int
    ctime: int
    mtime: int
    dtime: int
    crtime: int
    links_count: int
    blocks_512: int
    flags: int
    i_block: bytes

    @property
    def is_dir(self) -> bool:
        return (self.mode & S_IFMT) == S_IFDIR

    @property
    def is_regular_file(self) -> bool:
        return (self.mode & S_IFMT) == S_IFREG

    @property
    def is_symlink(self) -> bool:
        return (self.mode & S_IFMT) == S_IFLNK

    @property
    def uses_extents(self) -> bool:
        return bool(self.flags & EXT4_EXTENTS_FL)

    @property
    def is_deleted(self) -> bool:
        return self.dtime != 0 or self.links_count == 0

    @classmethod
    def from_bytes(cls, inode_num: int, raw: bytes) -> "Ext4Inode | None":
        """Parse an ext4 inode from raw inode table bytes (>= 128 bytes)."""
        if len(raw) < 128:
            return None

        mode, uid, size_lo, atime, ctime, mtime, dtime, gid, links_count, blocks_lo, flags = (
            struct.unpack_from("<HHIIIIIHHII", raw, 0x00)
        )
        i_block = raw[0x28:0x64]
        size_high = struct.unpack_from("<I", raw, 0x6C)[0]

        size_bytes = (size_lo | (size_high << 32)) if (mode & S_IFMT) == S_IFREG else size_lo

        crtime = 0
        if len(raw) >= 0x98:
            extra_isize = struct.unpack_from("<H", raw, 0x80)[0]
            if extra_isize >= 0x18:
                crtime = struct.unpack_from("<I", raw, 0x94)[0]

        return cls(
            inode_num=inode_num,
            mode=mode,
            uid=uid,
            gid=gid,
            size_bytes=size_bytes,
            atime=atime,
            ctime=ctime,
            mtime=mtime,
            dtime=dtime,
            crtime=crtime,
            links_count=links_count,
            blocks_512=blocks_lo,
            flags=flags,
            i_block=i_block,
        )


class Ext4InodeReader:
    """Reads ext4 inodes and resolves extent trees and legacy indirect block maps."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        sb: Ext4Superblock,
        bgdt: Ext4GroupDescriptorTable,
        max_extents: int | None = None,
    ) -> None:
        self._reader = reader
        self._sb = sb
        self._bgdt = bgdt
        self._max_extents = (
            max_extents if max_extents is not None else AppConfig().max_data_runs_per_attr
        )

    def read_inode(self, inode_num: int) -> Ext4Inode | None:
        """Read and parse 1-based inode `inode_num` from its block group inode table."""
        if inode_num < 1 or inode_num > self._sb.inodes_count:
            return None

        group = (inode_num - 1) // self._sb.inodes_per_group
        index = (inode_num - 1) % self._sb.inodes_per_group
        bgd = self._bgdt.get(group)
        if bgd is None or bgd.inode_table_block <= 0:
            return None

        off = self._sb.block_to_byte_offset(bgd.inode_table_block) + index * self._sb.inode_size
        if off < 0 or off + self._sb.inode_size > self._reader.size_bytes:
            return None

        try:
            raw = self._reader.read_at(off, self._sb.inode_size)
        except (DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
            return None

        return Ext4Inode.from_bytes(inode_num, raw)

    def _collect_extent_tree(
        self,
        node_bytes: bytes,
        expected_max_depth: int,
        visited_blocks: set[int],
        out_extents: list[Ext4Extent],
    ) -> bool:
        """Recursively parse an ext4 extent tree node into `out_extents`."""
        if len(node_bytes) < 12:
            return False

        eh_magic, eh_entries, eh_max, eh_depth, _eh_gen = struct.unpack_from(
            "<HHHHI", node_bytes, 0
        )
        if eh_magic != EXT4_EXTENT_MAGIC:
            return False
        if eh_depth > expected_max_depth or eh_depth > EXT4_MAX_EXTENT_DEPTH:
            return False
        if eh_entries > eh_max or 12 + eh_entries * 12 > len(node_bytes):
            return False

        if eh_depth == 0:
            for idx in range(eh_entries):
                if len(out_extents) >= self._max_extents:
                    return False
                ee_block, ee_len, ee_start_hi, ee_start_lo = struct.unpack_from(
                    "<IHHI", node_bytes, 12 + idx * 12
                )
                is_unwritten = ee_len > EXT4_EXTENT_UNWRITTEN_LIMIT
                actual_len = ee_len - EXT4_EXTENT_UNWRITTEN_LIMIT if is_unwritten else ee_len
                if actual_len == 0:
                    continue
                phys_start = ee_start_lo | (ee_start_hi << 32)
                out_extents.append(
                    Ext4Extent(
                        logical_block=ee_block,
                        length_blocks=actual_len,
                        physical_block=phys_start,
                        is_unwritten=is_unwritten,
                    )
                )
            return True

        # Internal index node (eh_depth > 0)
        for idx in range(eh_entries):
            _ei_block, ei_leaf_lo, ei_leaf_hi, _ei_unused = struct.unpack_from(
                "<IIHH", node_bytes, 12 + idx * 12
            )
            child_block = ei_leaf_lo | (ei_leaf_hi << 32)
            if (
                child_block < self._sb.first_data_block
                or child_block >= self._sb.total_blocks
                or child_block in visited_blocks
            ):
                return False
            visited_blocks.add(child_block)

            child_off = self._sb.block_to_byte_offset(child_block)
            if child_off < 0 or child_off + self._sb.block_size > self._reader.size_bytes:
                return False
            try:
                child_bytes = self._reader.read_at(child_off, self._sb.block_size)
            except (DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
                return False

            if not self._collect_extent_tree(
                child_bytes,
                expected_max_depth=eh_depth - 1,
                visited_blocks=visited_blocks,
                out_extents=out_extents,
            ):
                return False

        return True

    def _read_indirect_pointers(
        self,
        block_num: int,
        depth: int,
        remaining_needed: int,
        visited_blocks: set[int],
        out_blocks: list[int],
    ) -> bool:
        """Read legacy single/double/triple-indirect block pointer trees."""
        if len(out_blocks) >= remaining_needed:
            return True
        if block_num == 0:
            per_entry = (self._sb.block_size // 4) ** depth
            zeros = min(per_entry, remaining_needed - len(out_blocks))
            out_blocks.extend([0] * zeros)
            return True
        if (
            block_num < self._sb.first_data_block
            or block_num >= self._sb.total_blocks
            or block_num in visited_blocks
        ):
            return False
        visited_blocks.add(block_num)

        off = self._sb.block_to_byte_offset(block_num)
        if off < 0 or off + self._sb.block_size > self._reader.size_bytes:
            return False
        try:
            raw = self._reader.read_at(off, self._sb.block_size)
        except (DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
            return False

        ptrs_per_block = self._sb.block_size // 4
        ptrs = struct.unpack_from(f"<{ptrs_per_block}I", raw, 0)
        for ptr in ptrs:
            if len(out_blocks) >= remaining_needed:
                break
            if depth == 1:
                out_blocks.append(ptr)
            else:
                if not self._read_indirect_pointers(
                    ptr,
                    depth=depth - 1,
                    remaining_needed=remaining_needed,
                    visited_blocks=visited_blocks,
                    out_blocks=out_blocks,
                ):
                    return False
        return True

    def _resolve_legacy_blocks(
        self, inode: Ext4Inode, blocks_needed: int
    ) -> tuple[list[int], bool]:
        """Resolve legacy direct (0..11) and indirect (12..14) block pointers."""
        ptrs = struct.unpack_from("<15I", inode.i_block, 0)
        resolved: list[int] = []
        visited: set[int] = set()

        # Direct blocks 0..11
        for idx in range(min(12, blocks_needed)):
            resolved.append(ptrs[idx])

        # Single-indirect (12), double-indirect (13), triple-indirect (14)
        for depth, ind_idx in ((1, 12), (2, 13), (3, 14)):
            if len(resolved) >= blocks_needed:
                break
            if not self._read_indirect_pointers(
                ptrs[ind_idx],
                depth=depth,
                remaining_needed=blocks_needed,
                visited_blocks=visited,
                out_blocks=resolved,
            ):
                return [], False

        for blk in resolved:
            if blk != 0 and (blk < self._sb.first_data_block or blk >= self._sb.total_blocks):
                return [], False

        if not any(b != 0 for b in resolved):
            return [], False

        return resolved[:blocks_needed], True

    def resolve_data_extents(
        self,
        inode: Ext4Inode,
        max_bytes: int | None = None,
    ) -> tuple[tuple[tuple[int, int], ...], list[tuple[int, int]], bool]:
        """Resolve inode payload into byte `(offset, length)` extents and physical block ranges.

        Returns:
            (data_extents, phys_block_ranges, is_metadata_valid)
            Sparse / uninitialized regions in `data_extents` use `offset == -1`.
        """
        target_size = inode.size_bytes if max_bytes is None else min(inode.size_bytes, max_bytes)
        if target_size <= 0:
            return (), [], True

        block_size = self._sb.block_size
        blocks_needed = (target_size + block_size - 1) // block_size
        extents_out: list[tuple[int, int]] = []
        phys_ranges: list[tuple[int, int]] = []

        def append_extent(byte_off: int, byte_len: int) -> None:
            if byte_len <= 0:
                return
            if extents_out:
                prev_off, prev_len = extents_out[-1]
                if byte_off < 0 and prev_off < 0:
                    extents_out[-1] = (-1, prev_len + byte_len)
                    return
                if byte_off >= 0 and prev_off >= 0 and prev_off + prev_len == byte_off:
                    extents_out[-1] = (prev_off, prev_len + byte_len)
                    return
            extents_out.append((byte_off, byte_len))

        def append_phys_range(start_blk: int, blk_count: int) -> None:
            if blk_count <= 0:
                return
            if phys_ranges and phys_ranges[-1][0] + phys_ranges[-1][1] == start_blk:
                phys_ranges[-1] = (phys_ranges[-1][0], phys_ranges[-1][1] + blk_count)
            else:
                phys_ranges.append((start_blk, blk_count))

        if inode.uses_extents:
            leaf_extents: list[Ext4Extent] = []
            if not self._collect_extent_tree(
                inode.i_block,
                expected_max_depth=EXT4_MAX_EXTENT_DEPTH,
                visited_blocks=set(),
                out_extents=leaf_extents,
            ):
                return (), [], False

            if not leaf_extents:
                return (), [], False

            leaf_extents.sort(key=lambda e: e.logical_block)
            cur_logical = 0
            remaining = target_size

            for ext in leaf_extents:
                if cur_logical >= blocks_needed or remaining <= 0:
                    break
                if ext.logical_block > cur_logical:
                    gap_blocks = min(
                        ext.logical_block - cur_logical,
                        blocks_needed - cur_logical,
                    )
                    gap_bytes = min(gap_blocks * block_size, remaining)
                    append_extent(-1, gap_bytes)
                    cur_logical += gap_blocks
                    remaining -= gap_bytes
                    if remaining <= 0 or cur_logical >= blocks_needed:
                        break

                overlap_skip = max(0, cur_logical - ext.logical_block)
                avail_blocks = ext.length_blocks - overlap_skip
                if avail_blocks <= 0:
                    continue

                take_blocks = min(avail_blocks, blocks_needed - cur_logical)
                byte_len = min(take_blocks * block_size, remaining)

                if ext.is_unwritten:
                    append_extent(-1, byte_len)
                else:
                    start_phys = ext.physical_block + overlap_skip
                    if (
                        start_phys < self._sb.first_data_block
                        or start_phys + take_blocks > self._sb.total_blocks
                    ):
                        return (), [], False
                    append_extent(self._sb.block_to_byte_offset(start_phys), byte_len)
                    append_phys_range(start_phys, take_blocks)

                cur_logical += take_blocks
                remaining -= byte_len

            if remaining > 0:
                append_extent(-1, remaining)

            return tuple(extents_out), phys_ranges, True

        # Legacy direct / indirect block pointers
        block_list, valid = self._resolve_legacy_blocks(inode, blocks_needed)
        if not valid:
            return (), [], False

        remaining = target_size
        for blk in block_list:
            if remaining <= 0:
                break
            byte_len = min(block_size, remaining)
            if blk == 0:
                append_extent(-1, byte_len)
            else:
                append_extent(self._sb.block_to_byte_offset(blk), byte_len)
                append_phys_range(blk, 1)
            remaining -= byte_len

        return tuple(extents_out), phys_ranges, True
