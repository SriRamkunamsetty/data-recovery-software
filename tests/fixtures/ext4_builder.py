"""Synthetic ext2/ext3/ext4 filesystem image builder for forensic testing."""

import hashlib
import struct
from dataclasses import dataclass, field
from pathlib import Path

from recoverx.domain.enums import FileSystemType
from recoverx.filesystems.ext4.directory import (
    EXT4_FT_DIR,
    EXT4_FT_REG_FILE,
    EXT4_ROOT_INO,
)
from recoverx.filesystems.ext4.inode import (
    EXT4_EXTENT_MAGIC,
    EXT4_EXTENT_UNWRITTEN_LIMIT,
    EXT4_EXTENTS_FL,
    S_IFDIR,
    S_IFREG,
)
from recoverx.filesystems.ext4.superblock import (
    EXT4_FEATURE_INCOMPAT_64BIT,
    EXT4_FEATURE_INCOMPAT_EXTENTS,
    EXT4_FEATURE_INCOMPAT_FILETYPE,
    EXT4_SUPERBLOCK_MAGIC,
    EXT4_SUPERBLOCK_OFFSET,
    EXT4_SUPERBLOCK_SIZE,
)


@dataclass(slots=True)
class ExpectedExt4File:
    """Expected file metadata recorded in synthetic ext4 image manifest."""

    filename: str
    relative_path: str
    content: bytes
    sha256_hash: str
    is_deleted: bool
    is_overwritten: bool
    inode_num: int
    size_bytes: int
    first_block: int


@dataclass(slots=True)
class SyntheticExt4Manifest:
    """Manifest describing files and geometry produced by SyntheticExt4Builder."""

    image_path: Path
    filesystem_type: FileSystemType
    total_size_bytes: int
    block_size: int
    volume_offset_bytes: int
    files: list[ExpectedExt4File] = field(default_factory=list)

    def get_file(self, filename: str) -> ExpectedExt4File | None:
        """Find expected file metadata by filename."""
        for f in self.files:
            if f.filename == filename:
                return f
        return None


@dataclass(slots=True)
class _QueuedFile:
    filename: str
    subpath: str
    content: bytes
    is_deleted: bool
    is_overwritten: bool
    fragmented: bool
    depth_1_tree: bool
    has_unwritten_extent: bool
    use_extents: bool | None
    created_time: int
    modified_time: int
    deleted_time: int


@dataclass(slots=True)
class _DirRecordSpec:
    inode_num: int
    name: str
    file_type: int
    is_deleted: bool


def _aligned_dir_len(name_bytes: bytes) -> int:
    return ((8 + len(name_bytes) + 3) // 4) * 4


class SyntheticExt4Builder:
    """Constructs valid ext2/ext3/ext4 images with extents, legacy blocks, and slack entries."""

    def __init__(
        self,
        volume_label: str = "EXT4_TEST",
        block_size: int = 4096,
        blocks_per_group: int = 256,
        group_count: int = 2,
        inodes_per_group: int = 64,
        inode_size: int = 256,
        is_64bit: bool = True,
        use_extents: bool = True,
        corrupt_primary_superblock: bool = False,
        volume_offset_sectors: int = 0,
        sector_size: int = 512,
    ) -> None:
        if block_size not in (1024, 2048, 4096):
            raise ValueError(f"Unsupported block_size: {block_size}")
        self.volume_label = volume_label
        self.block_size = block_size
        self.blocks_per_group = blocks_per_group
        self.group_count = max(2, group_count)
        self.inodes_per_group = inodes_per_group
        self.inode_size = inode_size
        self.is_64bit = is_64bit
        self.use_extents = use_extents
        self.corrupt_primary_superblock = corrupt_primary_superblock
        self.volume_offset_sectors = volume_offset_sectors
        self.sector_size = sector_size
        self._files: list[_QueuedFile] = []

    def add_file(
        self,
        filename: str,
        content: bytes,
        subpath: str = "",
        is_deleted: bool = False,
        is_overwritten: bool = False,
        fragmented: bool = False,
        depth_1_tree: bool = False,
        has_unwritten_extent: bool = False,
        use_extents: bool | None = None,
        created_time: int = 1700000000,
        modified_time: int = 1700000500,
        deleted_time: int = 1700001000,
    ) -> "SyntheticExt4Builder":
        """Queue a file to be written into the synthetic ext4 image."""
        self._files.append(
            _QueuedFile(
                filename=filename,
                subpath=subpath.strip("/"),
                content=content,
                is_deleted=is_deleted,
                is_overwritten=is_overwritten,
                fragmented=fragmented,
                depth_1_tree=depth_1_tree,
                has_unwritten_extent=has_unwritten_extent,
                use_extents=use_extents,
                created_time=created_time,
                modified_time=modified_time,
                deleted_time=deleted_time,
            )
        )
        return self

    def build_bytes(self) -> tuple[bytearray, list[ExpectedExt4File]]:
        """Build the ext4 volume (plus optional prefix offset) and return raw image + manifest."""
        first_data_block = 1 if self.block_size == 1024 else 0
        total_blocks = first_data_block + self.group_count * self.blocks_per_group
        total_inodes = self.group_count * self.inodes_per_group
        desc_size = 64 if self.is_64bit else 32
        log_block_size = {1024: 0, 2048: 1, 4096: 2}[self.block_size]

        inode_table_blocks = (
            self.inodes_per_group * self.inode_size + self.block_size - 1
        ) // self.block_size

        vol_offset = self.volume_offset_sectors * self.sector_size
        vol_size = total_blocks * self.block_size
        image = bytearray(vol_offset + vol_size)

        # Group layout per group g:
        # [sb (if g in (0, 1))][gdt (if g in (0, 1))][block_bitmap][inode_bitmap][inode_table...]
        group_starts: list[int] = []
        block_bitmaps: list[int] = []
        inode_bitmaps: list[int] = []
        inode_tables: list[int] = []
        allocated_blocks: set[int] = set()

        for g in range(self.group_count):
            g_start = first_data_block + g * self.blocks_per_group
            group_starts.append(g_start)
            cursor = g_start
            if g in (0, 1):
                allocated_blocks.add(cursor)  # superblock block
                allocated_blocks.add(cursor + 1)  # GDT block
                cursor += 2
            bb_blk = cursor
            ib_blk = cursor + 1
            it_blk = cursor + 2
            block_bitmaps.append(bb_blk)
            inode_bitmaps.append(ib_blk)
            inode_tables.append(it_blk)
            allocated_blocks.add(bb_blk)
            allocated_blocks.add(ib_blk)
            for t in range(inode_table_blocks):
                allocated_blocks.add(it_blk + t)

        # Reserve metadata blocks in group 0 / 1 for data allocation
        next_free_block = inode_tables[0] + inode_table_blocks
        # Keep group 1 metadata blocks out of allocation
        group1_reserved = set(range(group_starts[1], inode_tables[1] + inode_table_blocks))

        def alloc_block(mark_allocated: bool = True) -> int:
            nonlocal next_free_block
            while next_free_block in allocated_blocks or next_free_block in group1_reserved:
                next_free_block += 1
            if next_free_block >= total_blocks:
                raise RuntimeError("Out of blocks in SyntheticExt4Builder")
            blk = next_free_block
            next_free_block += 1
            if mark_allocated:
                allocated_blocks.add(blk)
            return blk

        def write_block(blk: int, payload: bytes) -> None:
            off = vol_offset + blk * self.block_size
            padded = payload[: self.block_size].ljust(self.block_size, b"\x00")
            image[off : off + self.block_size] = padded

        def write_inode(
            ino: int,
            mode: int,
            size_bytes: int,
            links_count: int,
            flags: int,
            i_block: bytes,
            ctime: int = 1700000000,
            mtime: int = 1700000500,
            dtime: int = 0,
            crtime: int = 1700000000,
            blocks_512: int = 0,
        ) -> None:
            grp = (ino - 1) // self.inodes_per_group
            idx = (ino - 1) % self.inodes_per_group
            off = vol_offset + inode_tables[grp] * self.block_size + idx * self.inode_size
            buf = bytearray(self.inode_size)
            size_lo = size_bytes & 0xFFFFFFFF
            size_hi = (size_bytes >> 32) & 0xFFFFFFFF
            struct.pack_into(
                "<HHIIIIIHHII",
                buf,
                0x00,
                mode,
                1000,
                size_lo,
                mtime,
                ctime,
                mtime,
                dtime,
                1000,
                links_count,
                blocks_512,
                flags,
            )
            buf[0x28:0x64] = i_block[:60].ljust(60, b"\x00")
            if mode & S_IFREG:
                struct.pack_into("<I", buf, 0x6C, size_hi)
            if self.inode_size >= 0x98:
                struct.pack_into("<H", buf, 0x80, 0x1C)  # i_extra_isize
                struct.pack_into("<I", buf, 0x94, crtime)
            image[off : off + self.inode_size] = buf

        def make_inline_extent_i_block(extents: list[tuple[int, int, int, bool]]) -> bytes:
            buf = bytearray(60)
            struct.pack_into("<HHHHI", buf, 0, EXT4_EXTENT_MAGIC, len(extents), 4, 0, 0)
            for idx, (l_blk, length, p_blk, unwritten) in enumerate(extents[:4]):
                ee_len = (length + EXT4_EXTENT_UNWRITTEN_LIMIT) if unwritten else length
                struct.pack_into(
                    "<IHHI",
                    buf,
                    12 + idx * 12,
                    l_blk,
                    ee_len,
                    (p_blk >> 32) & 0xFFFF,
                    p_blk & 0xFFFFFFFF,
                )
            return bytes(buf)

        def make_depth1_extent_i_block(extents: list[tuple[int, int, int, bool]]) -> bytes:
            leaf_blk = alloc_block(mark_allocated=True)
            leaf_buf = bytearray(self.block_size)
            max_leaf = (self.block_size - 12) // 12
            struct.pack_into("<HHHHI", leaf_buf, 0, EXT4_EXTENT_MAGIC, len(extents), max_leaf, 0, 0)
            for idx, (l_blk, length, p_blk, unwritten) in enumerate(extents):
                ee_len = (length + EXT4_EXTENT_UNWRITTEN_LIMIT) if unwritten else length
                struct.pack_into(
                    "<IHHI",
                    leaf_buf,
                    12 + idx * 12,
                    l_blk,
                    ee_len,
                    (p_blk >> 32) & 0xFFFF,
                    p_blk & 0xFFFFFFFF,
                )
            write_block(leaf_blk, bytes(leaf_buf))

            root_buf = bytearray(60)
            struct.pack_into("<HHHHI", root_buf, 0, EXT4_EXTENT_MAGIC, 1, 4, 1, 0)
            first_l = extents[0][0] if extents else 0
            struct.pack_into(
                "<IIHH",
                root_buf,
                12,
                first_l,
                leaf_blk & 0xFFFFFFFF,
                (leaf_blk >> 32) & 0xFFFF,
                0,
            )
            return bytes(root_buf)

        def make_legacy_i_block(data_blocks: list[int]) -> bytes:
            buf = bytearray(60)
            ptrs = [0] * 15
            for idx in range(min(12, len(data_blocks))):
                ptrs[idx] = data_blocks[idx]
            if len(data_blocks) > 12:
                ind_blk = alloc_block(mark_allocated=True)
                ptrs[12] = ind_blk
                ind_buf = bytearray(self.block_size)
                ptrs_per_blk = self.block_size // 4
                for j, blk in enumerate(data_blocks[12 : 12 + ptrs_per_blk]):
                    struct.pack_into("<I", ind_buf, j * 4, blk)
                write_block(ind_blk, bytes(ind_buf))
            struct.pack_into("<15I", buf, 0, *ptrs)
            return bytes(buf)

        # Build directory tree structure: path -> inode_num
        next_inode = 11  # EXT4_GOOD_OLD_FIRST_INO
        dir_inodes: dict[str, int] = {"": EXT4_ROOT_INO}
        dir_entries: dict[int, list[_DirRecordSpec]] = {
            EXT4_ROOT_INO: [
                _DirRecordSpec(EXT4_ROOT_INO, ".", EXT4_FT_DIR, False),
                _DirRecordSpec(EXT4_ROOT_INO, "..", EXT4_FT_DIR, False),
            ]
        }

        def ensure_dir(subpath: str) -> int:
            if not subpath:
                return EXT4_ROOT_INO
            if subpath in dir_inodes:
                return dir_inodes[subpath]
            nonlocal next_inode
            parts = subpath.split("/")
            cur_path = ""
            parent_ino = EXT4_ROOT_INO
            for part in parts:
                cur_path = f"{cur_path}/{part}" if cur_path else part
                if cur_path not in dir_inodes:
                    new_ino = next_inode
                    next_inode += 1
                    dir_inodes[cur_path] = new_ino
                    dir_entries[parent_ino].append(
                        _DirRecordSpec(new_ino, part, EXT4_FT_DIR, False)
                    )
                    dir_entries[new_ino] = [
                        _DirRecordSpec(new_ino, ".", EXT4_FT_DIR, False),
                        _DirRecordSpec(parent_ino, "..", EXT4_FT_DIR, False),
                    ]
                parent_ino = dir_inodes[cur_path]
            return dir_inodes[subpath]

        expected_files: list[ExpectedExt4File] = []

        for qf in self._files:
            parent_ino = ensure_dir(qf.subpath)
            file_ino = next_inode
            next_inode += 1

            rel_path = f"{qf.subpath}/{qf.filename}" if qf.subpath else qf.filename
            dir_entries[parent_ino].append(
                _DirRecordSpec(file_ino, qf.filename, EXT4_FT_REG_FILE, qf.is_deleted)
            )

            file_use_extents = self.use_extents if qf.use_extents is None else qf.use_extents
            mark_data_allocated = (not qf.is_deleted) or qf.is_overwritten

            data = qf.content
            n_data_blocks = (len(data) + self.block_size - 1) // self.block_size
            data_blocks: list[int] = []

            if n_data_blocks > 0:
                if qf.fragmented and n_data_blocks >= 2:
                    # Allocate blocks with deliberate gaps to force multiple extents
                    for idx in range(n_data_blocks):
                        if idx > 0:
                            # Skip one block without marking it allocated so extents split
                            _ = alloc_block(mark_allocated=False)
                        blk = alloc_block(mark_allocated=mark_data_allocated)
                        data_blocks.append(blk)
                else:
                    for _ in range(n_data_blocks):
                        blk = alloc_block(mark_allocated=mark_data_allocated)
                        data_blocks.append(blk)

                for idx, blk in enumerate(data_blocks):
                    chunk = data[idx * self.block_size : (idx + 1) * self.block_size]
                    write_block(blk, chunk)

            # Build extents / legacy block map
            total_size = len(data)
            if file_use_extents:
                extents_list: list[tuple[int, int, int, bool]] = []
                if data_blocks:
                    run_l = 0
                    run_p = data_blocks[0]
                    run_len = 1
                    for idx in range(1, len(data_blocks)):
                        if data_blocks[idx] == run_p + run_len:
                            run_len += 1
                        else:
                            extents_list.append((run_l, run_len, run_p, False))
                            run_l = idx
                            run_p = data_blocks[idx]
                            run_len = 1
                    extents_list.append((run_l, run_len, run_p, False))

                if qf.has_unwritten_extent:
                    unwritten_blk = alloc_block(mark_allocated=mark_data_allocated)
                    extents_list.append((len(data_blocks), 1, unwritten_blk, True))
                    total_size += self.block_size
                    data = data + (b"\x00" * self.block_size)

                if qf.depth_1_tree or len(extents_list) > 4:
                    i_block_bytes = make_depth1_extent_i_block(extents_list)
                else:
                    i_block_bytes = make_inline_extent_i_block(extents_list)
                inode_flags = EXT4_EXTENTS_FL
            else:
                i_block_bytes = make_legacy_i_block(data_blocks)
                inode_flags = 0

            write_inode(
                ino=file_ino,
                mode=S_IFREG | 0o644,
                size_bytes=total_size,
                links_count=0 if qf.is_deleted else 1,
                flags=inode_flags,
                i_block=i_block_bytes,
                ctime=qf.created_time,
                mtime=qf.modified_time,
                dtime=qf.deleted_time if qf.is_deleted else 0,
                crtime=qf.created_time,
                blocks_512=(total_size + 511) // 512,
            )

            expected_files.append(
                ExpectedExt4File(
                    filename=qf.filename,
                    relative_path=rel_path,
                    content=data,
                    sha256_hash=hashlib.sha256(data).hexdigest(),
                    is_deleted=qf.is_deleted,
                    is_overwritten=qf.is_overwritten,
                    inode_num=file_ino,
                    size_bytes=total_size,
                    first_block=data_blocks[0] if data_blocks else 0,
                )
            )

        # Write directory data blocks and directory inodes (encoding deleted entries in slack!)
        for dir_ino, specs in dir_entries.items():
            dir_blk = alloc_block(mark_allocated=True)
            blk_buf = bytearray(self.block_size)

            # Group consecutive deleted entries into slack of the preceding active entry
            active_indices = [i for i, sp in enumerate(specs) if not sp.is_deleted]
            if not active_indices:
                raise RuntimeError("Directory must have at least '.' and '..' active entries")

            cursor = 0
            for idx, sp in enumerate(specs):
                name_b = sp.name.encode("utf-8")
                actual_len = _aligned_dir_len(name_b)
                if cursor + actual_len > self.block_size:
                    raise RuntimeError("Directory entries exceeded single block in fixture")

                if not sp.is_deleted:
                    # Find next active entry index (if any) to expand rec_len across slack
                    next_active_pos = None
                    for j in range(idx + 1, len(specs)):
                        if not specs[j].is_deleted:
                            # Sum actual lengths of deleted entries between idx and j
                            slack_bytes = sum(
                                _aligned_dir_len(specs[k].name.encode("utf-8"))
                                for k in range(idx + 1, j)
                            )
                            next_active_pos = cursor + actual_len + slack_bytes
                            break
                    rec_len = (
                        (next_active_pos - cursor)
                        if next_active_pos is not None
                        else (self.block_size - cursor)
                    )
                else:
                    # Deleted entry sits in slack space; give rec_len to end of slack/block
                    rec_len = self.block_size - cursor

                struct.pack_into(
                    "<IHBB",
                    blk_buf,
                    cursor,
                    sp.inode_num,
                    rec_len,
                    len(name_b),
                    sp.file_type,
                )
                blk_buf[cursor + 8 : cursor + 8 + len(name_b)] = name_b
                cursor += actual_len

            write_block(dir_blk, bytes(blk_buf))
            if self.use_extents:
                dir_iblock = make_inline_extent_i_block([(0, 1, dir_blk, False)])
                dir_flags = EXT4_EXTENTS_FL
            else:
                dir_iblock = make_legacy_i_block([dir_blk])
                dir_flags = 0

            write_inode(
                ino=dir_ino,
                mode=S_IFDIR | 0o755,
                size_bytes=self.block_size,
                links_count=2,
                flags=dir_flags,
                i_block=dir_iblock,
                blocks_512=self.block_size // 512,
            )

        # Populate block bitmaps
        free_blocks_per_group: list[int] = []
        for g in range(self.group_count):
            bm_buf = bytearray(self.block_size)
            used_in_group = 0
            g_start = group_starts[g]
            for bit in range(self.blocks_per_group):
                phys_blk = g_start + bit
                if phys_blk in allocated_blocks:
                    bm_buf[bit // 8] |= 1 << (bit % 8)
                    used_in_group += 1
            free_blocks_per_group.append(self.blocks_per_group - used_in_group)
            write_block(block_bitmaps[g], bytes(bm_buf))

        total_free_blocks = sum(free_blocks_per_group)

        # Build GDT buffer
        gdt_buf = bytearray(self.block_size)
        for g in range(self.group_count):
            off = g * desc_size
            struct.pack_into(
                "<IIIHHHH",
                gdt_buf,
                off,
                block_bitmaps[g] & 0xFFFFFFFF,
                inode_bitmaps[g] & 0xFFFFFFFF,
                inode_tables[g] & 0xFFFFFFFF,
                free_blocks_per_group[g] & 0xFFFF,
                (self.inodes_per_group - 11) & 0xFFFF,
                len(dir_entries) if g == 0 else 0,
                0,
            )
            if self.is_64bit and desc_size >= 64:
                struct.pack_into(
                    "<IIIHHH",
                    gdt_buf,
                    off + 0x20,
                    (block_bitmaps[g] >> 32) & 0xFFFFFFFF,
                    (inode_bitmaps[g] >> 32) & 0xFFFFFFFF,
                    (inode_tables[g] >> 32) & 0xFFFFFFFF,
                    (free_blocks_per_group[g] >> 16) & 0xFFFF,
                    0,
                    0,
                )

        # Write primary GDT (and backup GDT in group 1)
        write_block(first_data_block + 1, bytes(gdt_buf))
        write_block(group_starts[1] + 1, bytes(gdt_buf))

        # Helper to construct superblock bytes for a given block group number
        def build_superblock(group_nr: int) -> bytes:
            sb = bytearray(EXT4_SUPERBLOCK_SIZE)
            incompat = EXT4_FEATURE_INCOMPAT_FILETYPE
            if self.use_extents:
                incompat |= EXT4_FEATURE_INCOMPAT_EXTENTS
            if self.is_64bit:
                incompat |= EXT4_FEATURE_INCOMPAT_64BIT

            struct.pack_into(
                "<11I",
                sb,
                0x00,
                total_inodes,
                total_blocks & 0xFFFFFFFF,
                0,
                total_free_blocks & 0xFFFFFFFF,
                max(0, total_inodes - next_inode),
                first_data_block,
                log_block_size,
                log_block_size,
                self.blocks_per_group,
                self.blocks_per_group,
                self.inodes_per_group,
            )
            struct.pack_into("<H", sb, 0x38, EXT4_SUPERBLOCK_MAGIC)
            struct.pack_into("<I", sb, 0x4C, 1)  # s_rev_level = 1
            struct.pack_into("<I", sb, 0x54, 11)  # s_first_ino = 11
            struct.pack_into("<HH", sb, 0x58, self.inode_size, group_nr)
            struct.pack_into("<3I", sb, 0x5C, 0, incompat, 0)
            sb[0x68:0x78] = b"\x11\x22\x33\x44\x55\x66\x77\x88\x99\xaa\xbb\xcc\xdd\xee\xff\x00"
            vol_b = self.volume_label.encode("utf-8")[:16]
            sb[0x78 : 0x78 + len(vol_b)] = vol_b
            struct.pack_into("<H", sb, 0xFE, desc_size)
            struct.pack_into(
                "<3I",
                sb,
                0x150,
                (total_blocks >> 32) & 0xFFFFFFFF,
                0,
                (total_free_blocks >> 32) & 0xFFFFFFFF,
            )
            return bytes(sb)

        # Write primary superblock at vol_offset + 1024 (unless intentionally corrupted)
        if not self.corrupt_primary_superblock:
            primary_sb_off = vol_offset + EXT4_SUPERBLOCK_OFFSET
            image[primary_sb_off : primary_sb_off + EXT4_SUPERBLOCK_SIZE] = build_superblock(0)

        # Write backup superblock at group 1 start
        backup_sb_off = vol_offset + group_starts[1] * self.block_size
        image[backup_sb_off : backup_sb_off + EXT4_SUPERBLOCK_SIZE] = build_superblock(1)

        return image, expected_files

    def build(self, output_path: Path | str) -> SyntheticExt4Manifest:
        """Build and write the synthetic ext4 image to `output_path`."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        image, expected_files = self.build_bytes()
        path.write_bytes(image)
        return SyntheticExt4Manifest(
            image_path=path,
            filesystem_type=FileSystemType.EXT4,
            total_size_bytes=len(image),
            block_size=self.block_size,
            volume_offset_bytes=self.volume_offset_sectors * self.sector_size,
            files=expected_files,
        )
