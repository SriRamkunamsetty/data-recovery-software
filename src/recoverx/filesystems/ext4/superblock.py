"""Read-only ext2/ext3/ext4 superblock parser with backup superblock fallback."""

import struct
from dataclasses import dataclass

from recoverx.filesystems.base import CorruptedBootSectorError
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)

EXT4_SUPERBLOCK_OFFSET = 1024
EXT4_SUPERBLOCK_SIZE = 1024
EXT4_SUPERBLOCK_MAGIC = 0xEF53

EXT4_FEATURE_INCOMPAT_FILETYPE = 0x0002
EXT4_FEATURE_INCOMPAT_EXTENTS = 0x0040
EXT4_FEATURE_INCOMPAT_64BIT = 0x0080
EXT4_FEATURE_INCOMPAT_FLEX_BG = 0x0200

_VALID_LOG_BLOCK_SIZES = (0, 1, 2)  # 1024, 2048, 4096 bytes
_BACKUP_PROBE_GROUPS = (1, 3, 5, 7, 9)
_MAX_FALLBACK_SCAN_BYTES = 16 * 1024 * 1024


def _is_power_of_two(value: int) -> bool:
    return value > 0 and (value & (value - 1)) == 0


@dataclass(frozen=True)
class Ext4Superblock:
    """Parsed ext2/ext3/ext4 filesystem superblock."""

    base_offset: int
    block_size: int
    inodes_count: int
    total_blocks: int
    free_blocks_count: int
    free_inodes_count: int
    first_data_block: int
    log_block_size: int
    blocks_per_group: int
    inodes_per_group: int
    rev_level: int
    first_ino: int
    inode_size: int
    block_group_nr: int
    feature_compat: int
    feature_incompat: int
    feature_ro_compat: int
    uuid_bytes: bytes
    volume_name: str
    desc_size: int
    is_backup: bool = False
    superblock_block: int = 0

    @property
    def is_64bit(self) -> bool:
        """Whether 64-bit block numbers and 64-byte group descriptors are enabled."""
        return bool(self.feature_incompat & EXT4_FEATURE_INCOMPAT_64BIT)

    @property
    def uses_extents(self) -> bool:
        """Whether INCOMPAT_EXTENTS is enabled on this filesystem."""
        return bool(self.feature_incompat & EXT4_FEATURE_INCOMPAT_EXTENTS)

    @property
    def has_filetype(self) -> bool:
        """Whether directory entries store file_type in ext2_dir_entry_2."""
        return bool(self.feature_incompat & EXT4_FEATURE_INCOMPAT_FILETYPE)

    @property
    def group_count(self) -> int:
        """Total number of block groups on the volume."""
        data_blocks = max(1, self.total_blocks - self.first_data_block)
        return max(1, (data_blocks + self.blocks_per_group - 1) // self.blocks_per_group)

    @property
    def gdt_start_block(self) -> int:
        """Block number where the primary or backup Block Group Descriptor Table begins."""
        if self.is_backup:
            return self.superblock_block + 1
        return self.first_data_block + 1

    @property
    def uuid_str(self) -> str:
        """Formatted 128-bit UUID string."""
        if len(self.uuid_bytes) != 16:
            return ""
        h = self.uuid_bytes.hex()
        return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"

    def block_to_byte_offset(self, block_num: int) -> int:
        """Convert filesystem-relative block number to absolute device byte offset."""
        return self.base_offset + (block_num * self.block_size)

    @classmethod
    def from_bytes(
        cls,
        data: bytes,
        base_offset: int = 0,
        is_backup: bool = False,
        superblock_block: int | None = None,
    ) -> "Ext4Superblock":
        """Parse and validate a 1024-byte ext2/ext3/ext4 superblock buffer."""
        if len(data) < EXT4_SUPERBLOCK_SIZE:
            raise CorruptedBootSectorError(
                f"Superblock buffer too small: {len(data)} < {EXT4_SUPERBLOCK_SIZE}"
            )

        magic = struct.unpack_from("<H", data, 0x38)[0]
        if magic != EXT4_SUPERBLOCK_MAGIC:
            raise CorruptedBootSectorError(
                f"Invalid ext4 superblock magic: 0x{magic:04X} (expected 0xEF53)"
            )

        (
            inodes_count,
            blocks_count_lo,
            _r_blocks_lo,
            free_blocks_lo,
            free_inodes_count,
            first_data_block,
            log_block_size,
            _log_cluster_size,
            blocks_per_group,
            _clusters_per_group,
            inodes_per_group,
        ) = struct.unpack_from("<11I", data, 0x00)

        if log_block_size not in _VALID_LOG_BLOCK_SIZES:
            raise CorruptedBootSectorError(f"Unsupported ext4 s_log_block_size: {log_block_size}")
        block_size = 1024 << log_block_size

        if first_data_block not in (0, 1):
            raise CorruptedBootSectorError(f"Invalid ext4 s_first_data_block: {first_data_block}")

        if blocks_per_group <= 0 or blocks_per_group > 65536 * 8:
            raise CorruptedBootSectorError(f"Invalid ext4 s_blocks_per_group: {blocks_per_group}")
        if inodes_per_group <= 0 or inodes_count <= 0:
            raise CorruptedBootSectorError(
                f"Invalid ext4 inode counts: inodes={inodes_count}, per_group={inodes_per_group}"
            )

        rev_level = struct.unpack_from("<I", data, 0x4C)[0]
        first_ino = struct.unpack_from("<I", data, 0x54)[0]
        raw_inode_size, block_group_nr = struct.unpack_from("<HH", data, 0x58)
        feature_compat, feature_incompat, feature_ro_compat = struct.unpack_from("<3I", data, 0x5C)

        if rev_level == 0:
            inode_size = 128
            first_ino = 11
        else:
            inode_size = raw_inode_size
            if inode_size < 128 or not _is_power_of_two(inode_size) or inode_size > block_size:
                raise CorruptedBootSectorError(f"Invalid ext4 s_inode_size: {inode_size}")
            if first_ino == 0:
                first_ino = 11

        raw_desc_size = struct.unpack_from("<H", data, 0xFE)[0]
        blocks_count_hi, _r_blocks_hi, free_blocks_hi = struct.unpack_from("<3I", data, 0x150)

        is_64bit = bool(feature_incompat & EXT4_FEATURE_INCOMPAT_64BIT)
        if is_64bit:
            total_blocks = blocks_count_lo | (blocks_count_hi << 32)
            free_blocks_count = free_blocks_lo | (free_blocks_hi << 32)
            if (
                raw_desc_size >= 64
                and _is_power_of_two(raw_desc_size)
                and raw_desc_size <= block_size
            ):
                desc_size = raw_desc_size
            else:
                desc_size = 64
        else:
            total_blocks = blocks_count_lo
            free_blocks_count = free_blocks_lo
            desc_size = 32

        if total_blocks <= first_data_block:
            raise CorruptedBootSectorError(
                f"Invalid ext4 total_blocks ({total_blocks}) <= first_data_block "
                f"({first_data_block})"
            )

        uuid_bytes = data[0x68:0x78]
        raw_vol_name = data[0x78:0x88]
        volume_name = raw_vol_name.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()

        resolved_sb_block = (
            superblock_block
            if superblock_block is not None
            else (
                first_data_block + block_group_nr * blocks_per_group
                if is_backup
                else first_data_block
            )
        )

        return cls(
            base_offset=base_offset,
            block_size=block_size,
            inodes_count=inodes_count,
            total_blocks=total_blocks,
            free_blocks_count=free_blocks_count,
            free_inodes_count=free_inodes_count,
            first_data_block=first_data_block,
            log_block_size=log_block_size,
            blocks_per_group=blocks_per_group,
            inodes_per_group=inodes_per_group,
            rev_level=rev_level,
            first_ino=first_ino,
            inode_size=inode_size,
            block_group_nr=block_group_nr,
            feature_compat=feature_compat,
            feature_incompat=feature_incompat,
            feature_ro_compat=feature_ro_compat,
            uuid_bytes=uuid_bytes,
            volume_name=volume_name,
            desc_size=desc_size,
            is_backup=is_backup,
            superblock_block=resolved_sb_block,
        )

    @classmethod
    def from_reader(
        cls,
        reader: ReadOnlyBlockDevice,
        base_offset: int = 0,
    ) -> "Ext4Superblock":
        """Read and validate primary superblock at base_offset+1024 with backup fallback."""
        primary_off = base_offset + EXT4_SUPERBLOCK_OFFSET
        if primary_off + EXT4_SUPERBLOCK_SIZE <= reader.size_bytes:
            try:
                raw_primary = reader.read_at(primary_off, EXT4_SUPERBLOCK_SIZE)
                if len(raw_primary) == EXT4_SUPERBLOCK_SIZE:
                    sb = cls.from_bytes(
                        raw_primary,
                        base_offset=base_offset,
                        is_backup=False,
                    )
                    if sb.block_group_nr == 0:
                        return sb
            except (CorruptedBootSectorError, DeviceReadError, DeviceOutOfBoundsError):
                pass
            except DeviceClosedError as exc:
                raise CorruptedBootSectorError(f"Device closed: {exc}") from exc

        # Fallback 1: Probe standard sparse_super backup locations
        for block_size in (4096, 2048, 1024):
            bpg = 8 * block_size
            first_blk = 1 if block_size == 1024 else 0
            for group in _BACKUP_PROBE_GROUPS:
                sb_block = first_blk + group * bpg
                off = base_offset + sb_block * block_size
                if off + EXT4_SUPERBLOCK_SIZE > reader.size_bytes:
                    break
                try:
                    buf = reader.read_at(off, EXT4_SUPERBLOCK_SIZE)
                    if len(buf) == EXT4_SUPERBLOCK_SIZE and buf[0x38:0x3A] == b"\x53\xef":
                        cand = cls.from_bytes(
                            buf,
                            base_offset=base_offset,
                            is_backup=True,
                            superblock_block=sb_block,
                        )
                        if cand.block_size == block_size:
                            return cand
                except (CorruptedBootSectorError, DeviceReadError, DeviceOutOfBoundsError):
                    continue
                except DeviceClosedError as exc:
                    raise CorruptedBootSectorError(f"Device closed: {exc}") from exc

        # Fallback 2: Bounded 1024-byte aligned scan for smaller synthetic/custom-bpg volumes
        avail = reader.size_bytes - base_offset
        scan_limit = base_offset + min(avail, _MAX_FALLBACK_SCAN_BYTES)
        chunk_size = 64 * 1024
        pos = base_offset + 2048
        while pos + EXT4_SUPERBLOCK_SIZE <= scan_limit:
            to_read = min(chunk_size, scan_limit - pos)
            try:
                chunk = reader.read_at(pos, to_read)
            except (DeviceReadError, DeviceOutOfBoundsError):
                pos += chunk_size
                continue
            except DeviceClosedError as exc:
                raise CorruptedBootSectorError(f"Device closed: {exc}") from exc

            step = 0
            while step + EXT4_SUPERBLOCK_SIZE <= len(chunk):
                if chunk[step + 0x38 : step + 0x3A] == b"\x53\xef":
                    rel_off = (pos + step) - base_offset
                    try:
                        cand = cls.from_bytes(
                            chunk[step : step + EXT4_SUPERBLOCK_SIZE],
                            base_offset=base_offset,
                            is_backup=True,
                        )
                    except CorruptedBootSectorError:
                        step += 1024
                        continue

                    if rel_off % cand.block_size == 0:
                        cand_blk = rel_off // cand.block_size
                        expected_valid = (
                            cand_blk
                            == cand.first_data_block + cand.block_group_nr * cand.blocks_per_group
                            if cand.block_group_nr > 0
                            else (
                                cand_blk > cand.first_data_block
                                and (cand_blk - cand.first_data_block) % cand.blocks_per_group == 0
                            )
                        )
                        if expected_valid:
                            return cls.from_bytes(
                                chunk[step : step + EXT4_SUPERBLOCK_SIZE],
                                base_offset=base_offset,
                                is_backup=True,
                                superblock_block=cand_blk,
                            )
                step += 1024
            pos += to_read

        raise CorruptedBootSectorError(
            f"No valid primary or backup ext4 superblock found at offset {base_offset}"
        )
