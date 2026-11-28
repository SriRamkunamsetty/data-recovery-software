"""Read-only ext2/ext3/ext4 directory traversal and slack-space deleted entry parser."""

import struct
from collections.abc import Iterator
from dataclasses import dataclass

from recoverx.carving.scanner import CancellationToken
from recoverx.config import AppConfig
from recoverx.filesystems.ext4.inode import Ext4Inode, Ext4InodeReader
from recoverx.filesystems.ext4.superblock import Ext4Superblock
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)

EXT4_ROOT_INO = 2

EXT4_FT_UNKNOWN = 0
EXT4_FT_REG_FILE = 1
EXT4_FT_DIR = 2
EXT4_FT_CHRDEV = 3
EXT4_FT_BLKDEV = 4
EXT4_FT_FIFO = 5
EXT4_FT_SOCK = 6
EXT4_FT_SYMLINK = 7
EXT4_FT_DIR_CSUM = 0xDE

_MAX_DIR_BYTES = 64 * 1024 * 1024


def _aligned_entry_len(name_len: int) -> int:
    return ((8 + name_len + 3) // 4) * 4


def _decode_plausible_name(raw_name: bytes) -> str | None:
    """Decode directory entry name, rejecting NULs, slashes, and control characters."""
    if not raw_name or raw_name in (b".", b".."):
        return None
    if b"\x00" in raw_name or b"/" in raw_name:
        return None
    try:
        decoded = raw_name.decode("utf-8")
    except UnicodeDecodeError:
        return None
    for ch in decoded:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            return None
    return decoded


@dataclass(frozen=True)
class Ext4DirectoryEntry:
    """Parsed `ext2_dir_entry_2` active or slack-space deleted directory entry."""

    inode_num: int
    name: str
    file_type: int
    is_deleted: bool
    rec_len: int


@dataclass(frozen=True)
class Ext4LocatedEntry:
    """Directory entry resolved with its full relative path and target inode."""

    entry: Ext4DirectoryEntry
    inode: Ext4Inode | None
    full_path: str
    is_deleted: bool


def _scan_slack_entries(
    block_data: bytes,
    start: int,
    end: int,
    inodes_count: int,
) -> list[Ext4DirectoryEntry]:
    """Scan unzeroed directory slack space for deleted `ext2_dir_entry_2` records."""
    found: list[Ext4DirectoryEntry] = []
    block_len = len(block_data)
    s_pos = start

    while s_pos + 8 <= end:
        s_ino, s_rec_len, s_name_len, s_ft = struct.unpack_from("<IHBB", block_data, s_pos)
        if (
            1 <= s_ino <= inodes_count
            and 1 <= s_name_len <= 255
            and s_rec_len >= 8
            and s_rec_len % 4 == 0
            and 8 + s_name_len <= s_rec_len
            and s_pos + 8 + s_name_len <= end
            and s_pos + s_rec_len <= block_len
            and s_ft in (EXT4_FT_UNKNOWN, EXT4_FT_REG_FILE, EXT4_FT_DIR, EXT4_FT_SYMLINK)
        ):
            raw_name = block_data[s_pos + 8 : s_pos + 8 + s_name_len]
            name = _decode_plausible_name(raw_name)
            if name is not None:
                found.append(
                    Ext4DirectoryEntry(
                        inode_num=s_ino,
                        name=name,
                        file_type=s_ft,
                        is_deleted=True,
                        rec_len=s_rec_len,
                    )
                )
                s_pos += _aligned_entry_len(s_name_len)
                continue
        s_pos += 4

    return found


def parse_directory_block(block_data: bytes, inodes_count: int) -> list[Ext4DirectoryEntry]:
    """Parse active and slack-space deleted entries from one directory block."""
    entries: list[Ext4DirectoryEntry] = []
    block_size = len(block_data)
    pos = 0

    while pos + 8 <= block_size:
        inode_num, rec_len, name_len, file_type = struct.unpack_from("<IHBB", block_data, pos)
        if rec_len < 8 or rec_len % 4 != 0 or pos + rec_len > block_size:
            break

        # ext4 metadata_csum directory tail record
        if inode_num == 0 and rec_len == 12 and file_type == EXT4_FT_DIR_CSUM:
            pos += rec_len
            continue

        if (
            1 <= inode_num <= inodes_count
            and 1 <= name_len <= 255
            and 8 + name_len <= rec_len
            and file_type <= EXT4_FT_SYMLINK
        ):
            raw_name = block_data[pos + 8 : pos + 8 + name_len]
            if raw_name not in (b".", b".."):
                name = _decode_plausible_name(raw_name)
                if name is not None:
                    entries.append(
                        Ext4DirectoryEntry(
                            inode_num=inode_num,
                            name=name,
                            file_type=file_type,
                            is_deleted=False,
                            rec_len=rec_len,
                        )
                    )
            actual_len = _aligned_entry_len(name_len)
            if pos + actual_len < pos + rec_len:
                entries.extend(
                    _scan_slack_entries(
                        block_data,
                        start=pos + actual_len,
                        end=pos + rec_len,
                        inodes_count=inodes_count,
                    )
                )
        elif inode_num == 0 and rec_len > 8:
            entries.extend(
                _scan_slack_entries(
                    block_data,
                    start=pos + 8,
                    end=pos + rec_len,
                    inodes_count=inodes_count,
                )
            )

        pos += rec_len

    return entries


class Ext4DirectoryWalker:
    """Iterative cycle-safe directory tree walker for ext2/ext3/ext4 volumes."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        sb: Ext4Superblock,
        inode_reader: Ext4InodeReader,
        max_entries: int | None = None,
    ) -> None:
        self._reader = reader
        self._sb = sb
        self._inode_reader = inode_reader
        self._max_entries = (
            max_entries if max_entries is not None else AppConfig().max_directory_entries
        )
        self.visited_inodes: set[int] = set()
        self.active_inodes: set[int] = set()

    def _read_directory_blocks(self, dir_inode: Ext4Inode) -> Iterator[bytes]:
        extents, _, valid = self._inode_reader.resolve_data_extents(
            dir_inode, max_bytes=_MAX_DIR_BYTES
        )
        if not valid or not extents:
            return

        block_size = self._sb.block_size
        for byte_off, byte_len in extents:
            if byte_off < 0 or byte_len <= 0:
                continue
            pos = 0
            while pos + block_size <= byte_len:
                abs_off = byte_off + pos
                if abs_off + block_size > self._reader.size_bytes:
                    break
                try:
                    blk = self._reader.read_at(abs_off, block_size)
                    if len(blk) == block_size:
                        yield blk
                except (DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
                    pass
                pos += block_size

    def walk_all_entries(
        self,
        cancellation_token: CancellationToken | None = None,
    ) -> Iterator[Ext4LocatedEntry]:
        """Walk the filesystem starting at root inode 2, yielding regular files."""
        self.visited_inodes.clear()
        self.active_inodes.clear()

        stack: list[tuple[int, str, bool]] = [(EXT4_ROOT_INO, "", False)]
        emitted_count = 0

        while stack:
            if cancellation_token and cancellation_token.is_cancelled:
                break
            if emitted_count >= self._max_entries:
                break

            dir_ino, rel_prefix, parent_deleted = stack.pop()
            if dir_ino in self.visited_inodes:
                continue
            self.visited_inodes.add(dir_ino)

            dir_inode = self._inode_reader.read_inode(dir_ino)
            if dir_inode is None or not dir_inode.is_dir:
                continue

            for block_data in self._read_directory_blocks(dir_inode):
                if cancellation_token and cancellation_token.is_cancelled:
                    break
                if emitted_count >= self._max_entries:
                    break

                dir_entries = parse_directory_block(block_data, self._sb.inodes_count)
                for entry in dir_entries:
                    if cancellation_token and cancellation_token.is_cancelled:
                        break
                    if emitted_count >= self._max_entries:
                        break

                    target_inode = self._inode_reader.read_inode(entry.inode_num)
                    entry_is_deleted = (
                        parent_deleted
                        or entry.is_deleted
                        or (target_inode is not None and target_inode.is_deleted)
                    )
                    if not entry_is_deleted:
                        self.active_inodes.add(entry.inode_num)

                    full_path = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                    is_dir = entry.file_type == EXT4_FT_DIR or (
                        target_inode is not None and target_inode.is_dir
                    )
                    if is_dir:
                        if entry.inode_num not in self.visited_inodes:
                            stack.append((entry.inode_num, full_path, entry_is_deleted))
                        continue

                    # Skip non-regular special file types (symlinks, fifos, sockets, devices)
                    if entry.file_type in (
                        EXT4_FT_CHRDEV,
                        EXT4_FT_BLKDEV,
                        EXT4_FT_FIFO,
                        EXT4_FT_SOCK,
                        EXT4_FT_SYMLINK,
                    ):
                        continue
                    if (
                        target_inode is not None
                        and target_inode.mode != 0
                        and not target_inode.is_regular_file
                    ):
                        continue

                    emitted_count += 1
                    yield Ext4LocatedEntry(
                        entry=entry,
                        inode=target_inode,
                        full_path=full_path,
                        is_deleted=entry_is_deleted,
                    )
