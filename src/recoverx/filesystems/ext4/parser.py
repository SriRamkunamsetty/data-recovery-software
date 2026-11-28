"""High-level read-only ext2/ext3/ext4 metadata parser and recovery engine."""

import hashlib
from pathlib import Path
from typing import Any

from recoverx.carving.registry import SignatureRegistry
from recoverx.carving.scanner import CancellationToken
from recoverx.config import AppConfig
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import (
    AllocationState,
    CandidateStatus,
    FileSystemType,
    RecoverySourceMethod,
)
from recoverx.domain.filesystem import FileSystemInfo
from recoverx.filesystems.base import (
    CorruptedBootSectorError,
    ExtentBlockDevice,
    FileSystemParser,
    stream_extents_sha256,
)
from recoverx.filesystems.ext4.directory import EXT4_ROOT_INO, Ext4DirectoryWalker
from recoverx.filesystems.ext4.inode import (
    Ext4BlockBitmap,
    Ext4GroupDescriptorTable,
    Ext4InodeReader,
)
from recoverx.filesystems.ext4.superblock import Ext4Superblock
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice


def _validate_extents(
    reader: ReadOnlyBlockDevice,
    data_extents: tuple[tuple[int, int], ...],
    file_size: int,
    validator: Any,
) -> tuple[CandidateStatus, str]:
    """Run a registered format validator over contiguous or fragmented extents."""
    if len(data_extents) == 1 and data_extents[0][0] >= 0:
        val_res = validator.validate(
            reader,
            header_offset=data_extents[0][0],
            max_search_bytes=max(file_size, 4096),
        )
    else:
        extent_dev = ExtentBlockDevice(reader, data_extents)
        try:
            val_res = validator.validate(
                extent_dev,
                header_offset=0,
                max_search_bytes=max(file_size, 4096),
            )
        finally:
            extent_dev.close()

    if val_res.status == CandidateStatus.STRUCTURE_VALIDATED:
        return CandidateStatus.STRUCTURE_VALIDATED, ""
    if val_res.status == CandidateStatus.TRUNCATED:
        return CandidateStatus.TRUNCATED, val_res.notes or ""
    return CandidateStatus.UNVERIFIED, val_res.notes or "Format structure validation failed"


class Ext4FileSystem(FileSystemParser):
    """Read-only metadata parser and candidate recovery engine for ext2/ext3/ext4 volumes."""

    def __init__(self, registry: SignatureRegistry | None = None) -> None:
        self.registry = registry or SignatureRegistry.default_registry()

    def detect(self, reader: ReadOnlyBlockDevice, base_offset: int = 0) -> bool:
        """Probe whether a valid ext2/ext3/ext4 superblock exists at `base_offset`."""
        try:
            Ext4Superblock.from_reader(reader, base_offset=base_offset)
            return True
        except (CorruptedBootSectorError, Exception):
            return False

    def get_fs_info(
        self, reader: ReadOnlyBlockDevice, base_offset: int = 0
    ) -> FileSystemInfo | None:
        """Extract high-level ext4 filesystem geometry and metadata."""
        try:
            sb = Ext4Superblock.from_reader(reader, base_offset=base_offset)
        except CorruptedBootSectorError:
            return None

        root_offset = sb.block_to_byte_offset(sb.first_data_block)
        try:
            bgdt = Ext4GroupDescriptorTable.from_reader(reader, sb)
            inode_reader = Ext4InodeReader(reader, sb, bgdt)
            root_inode = inode_reader.read_inode(EXT4_ROOT_INO)
            if root_inode is not None:
                extents, _, valid = inode_reader.resolve_data_extents(root_inode)
                if valid and extents and extents[0][0] >= 0:
                    root_offset = extents[0][0]
        except Exception:
            pass

        free_blocks = min(sb.total_blocks, max(0, sb.free_blocks_count))

        return FileSystemInfo(
            fs_type=FileSystemType.EXT4,
            volume_label=sb.volume_name,
            cluster_size_bytes=sb.block_size,
            total_clusters=sb.total_blocks,
            free_clusters=free_blocks,
            serial_number=sb.uuid_str,
            is_damaged=sb.is_backup,
            damage_notes=(
                "Loaded from backup superblock (primary superblock damaged)" if sb.is_backup else ""
            ),
            root_directory_offset_bytes=max(0, root_offset),
        )

    def recover_candidates(
        self,
        reader: ReadOnlyBlockDevice,
        base_offset: int = 0,
        include_active: bool = False,
        cancellation_token: CancellationToken | None = None,
    ) -> list[RecoveryCandidate]:
        """Traverse ext4 directories (including slack entries) and recover candidates."""
        cfg = AppConfig()
        sb = Ext4Superblock.from_reader(reader, base_offset=base_offset)
        bgdt = Ext4GroupDescriptorTable.from_reader(reader, sb)
        inode_reader = Ext4InodeReader(reader, sb, bgdt)
        bitmap = Ext4BlockBitmap(reader, sb, bgdt)
        walker = Ext4DirectoryWalker(
            reader=reader,
            sb=sb,
            inode_reader=inode_reader,
            max_entries=cfg.max_directory_entries,
        )

        located_entries = list(walker.walk_all_entries(cancellation_token=cancellation_token))

        candidates: list[RecoveryCandidate] = []
        cand_idx = 0

        for located in located_entries:
            if cancellation_token and cancellation_token.is_cancelled:
                break

            is_deleted = located.is_deleted
            if not include_active and not is_deleted:
                continue

            cand_idx += 1
            entry = located.entry
            inode = located.inode
            filename = entry.name
            rel_path = located.full_path
            ext = Path(filename).suffix.lstrip(".").lower()

            status: CandidateStatus
            allocation_state = (
                AllocationState.DELETED_CHAIN_ASSUMED if is_deleted else AllocationState.ALLOCATED
            )
            status_reason = ""
            sha256_hash: str | None = None
            source_offset = sb.base_offset
            data_extents: tuple[tuple[int, int], ...] = ()
            created_at: float | None = None
            modified_at: float | None = None
            file_size = 0

            if inode is None or inode.mode == 0:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = "Inode metadata missing or cleared"
            elif is_deleted and entry.inode_num in walker.active_inodes:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.OVERWRITTEN
                status_reason = "Inode reallocated to an active file"
            else:
                file_size = inode.size_bytes
                if inode.crtime > 0:
                    created_at = float(inode.crtime)
                elif inode.ctime > 0:
                    created_at = float(inode.ctime)
                if inode.mtime > 0:
                    modified_at = float(inode.mtime)

                if file_size > cfg.max_declared_file_size_bytes:
                    status = CandidateStatus.UNVERIFIED
                    allocation_state = AllocationState.DAMAGED_METADATA
                    status_reason = (
                        f"Declared file size ({file_size} B) exceeds safety limit "
                        f"({cfg.max_declared_file_size_bytes} B)"
                    )
                elif file_size == 0:
                    status = CandidateStatus.METADATA_RECOVERED
                    allocation_state = (
                        AllocationState.UNALLOCATED if is_deleted else AllocationState.ALLOCATED
                    )
                    sha256_hash = hashlib.sha256(b"").hexdigest()
                else:
                    data_extents, phys_ranges, meta_valid = inode_reader.resolve_data_extents(inode)
                    if not meta_valid or not data_extents:
                        status = CandidateStatus.UNVERIFIED
                        allocation_state = AllocationState.DAMAGED_METADATA
                        status_reason = "Invalid or empty ext4 extent/block map"
                        data_extents = ()
                    else:
                        first_phys = next((off for off, _ in data_extents if off >= 0), None)
                        source_offset = first_phys if first_phys is not None else sb.base_offset

                        if is_deleted:
                            all_free, _ = bitmap.are_blocks_unallocated(phys_ranges)
                            if not all_free:
                                status = CandidateStatus.UNVERIFIED
                                allocation_state = AllocationState.OVERWRITTEN
                                status_reason = (
                                    "One or more data blocks reallocated in block bitmap"
                                )
                            else:
                                allocation_state = AllocationState.DELETED_CHAIN_ASSUMED
                                try:
                                    validator = self.registry.get_validator_for_extension(ext)
                                    if validator is not None:
                                        status, status_reason = _validate_extents(
                                            reader, data_extents, file_size, validator
                                        )
                                        if status in (
                                            CandidateStatus.STRUCTURE_VALIDATED,
                                            CandidateStatus.TRUNCATED,
                                        ):
                                            sha256_hash = stream_extents_sha256(
                                                reader, data_extents
                                            )
                                    else:
                                        sha256_hash = stream_extents_sha256(reader, data_extents)
                                        status = CandidateStatus.METADATA_RECOVERED
                                except DeviceReadError:
                                    status = CandidateStatus.PARTIALLY_READABLE
                                    status_reason = "Unreadable sectors encountered"
                                except Exception as exc:
                                    status = CandidateStatus.UNVERIFIED
                                    status_reason = f"Validation read error: {exc}"
                        else:
                            allocation_state = AllocationState.ALLOCATED
                            extent_bytes = sum(ln for _, ln in data_extents)
                            try:
                                sha256_hash = stream_extents_sha256(reader, data_extents)
                                if extent_bytes < file_size:
                                    status = CandidateStatus.TRUNCATED
                                    status_reason = "Extent map shorter than declared file size"
                                else:
                                    status = CandidateStatus.METADATA_RECOVERED
                            except DeviceReadError:
                                status = CandidateStatus.PARTIALLY_READABLE
                                status_reason = "Unreadable sectors encountered"
                            except Exception:
                                status = CandidateStatus.METADATA_RECOVERED
                                sha256_hash = None

            note_parts = [f"ext4 inode {entry.inode_num}"]
            if entry.is_deleted:
                note_parts.append("directory slack")
            if sb.is_backup:
                note_parts.append("backup superblock")

            candidates.append(
                RecoveryCandidate(
                    candidate_id=f"ext4-{sb.base_offset}-{entry.inode_num}-{cand_idx:04d}",
                    filename=filename,
                    relative_path=rel_path,
                    extension=ext,
                    size_bytes=file_size,
                    source_offset=source_offset,
                    source_method=RecoverySourceMethod.METADATA,
                    status=status,
                    sha256_hash=sha256_hash,
                    created_at=created_at,
                    modified_at=modified_at,
                    notes=", ".join(note_parts),
                    allocation_state=allocation_state,
                    status_reason=status_reason,
                    data_extents=data_extents,
                )
            )

        return candidates
