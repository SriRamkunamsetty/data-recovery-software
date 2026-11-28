"""High-level FAT12/16/32 filesystem metadata recovery parser."""

import hashlib
from pathlib import Path

from recoverx.carving.registry import SignatureRegistry
from recoverx.carving.scanner import CancellationToken
from recoverx.config import AppConfig
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import AllocationState, CandidateStatus, RecoverySourceMethod
from recoverx.domain.filesystem import FileSystemInfo
from recoverx.filesystems.base import (
    CorruptedBootSectorError,
    FileSystemParser,
    stream_extents_sha256,
)
from recoverx.filesystems.fat.bpb import FatBpb
from recoverx.filesystems.fat.directory import FatDirectoryWalker
from recoverx.filesystems.fat.entry import fat_iso_to_epoch
from recoverx.filesystems.fat.fat_table import FatTableReader
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice


def _open_fat_table(
    reader: ReadOnlyBlockDevice,
    bpb: FatBpb,
    max_chain_length: int | None = None,
) -> FatTableReader:
    """Open FAT #0, falling back to FAT #1 if FAT #0 failed to read or is all zeros."""
    fat0 = FatTableReader.from_bpb(
        reader=reader,
        bpb=bpb,
        fat_index=0,
        max_chain_length=max_chain_length,
    )
    if (fat0.read_failed or fat0.is_all_zeros()) and bpb.num_fats >= 2:
        fat1 = FatTableReader.from_bpb(
            reader=reader,
            bpb=bpb,
            fat_index=1,
            max_chain_length=max_chain_length,
        )
        if not fat1.read_failed and (not fat1.is_all_zeros() or fat0.read_failed):
            return fat1
    return fat0


class FatFileSystem(FileSystemParser):
    """Read-only metadata parser and recovery engine for FAT12, FAT16, and FAT32 volumes."""

    def __init__(self, registry: SignatureRegistry | None = None) -> None:
        self.registry = registry or SignatureRegistry.default_registry()

    def detect(self, reader: ReadOnlyBlockDevice, base_offset: int = 0) -> bool:
        """Probe if a valid FAT filesystem exists at base_offset."""
        try:
            FatBpb.from_reader(reader, base_offset=base_offset)
            return True
        except (CorruptedBootSectorError, Exception):
            return False

    def get_fs_info(
        self, reader: ReadOnlyBlockDevice, base_offset: int = 0
    ) -> FileSystemInfo | None:
        """Extract filesystem metadata and cluster parameters."""
        try:
            bpb = FatBpb.from_reader(reader, base_offset=base_offset)
        except CorruptedBootSectorError:
            return None

        free_clusters = 0
        try:
            fat_table = _open_fat_table(
                reader, bpb, max_chain_length=AppConfig().max_fat_chain_length
            )
            free_clusters = min(bpb.total_clusters, max(0, fat_table.count_free_clusters()))
        except Exception:
            free_clusters = 0

        return FileSystemInfo(
            fs_type=bpb.filesystem_type,
            volume_label=bpb.volume_label,
            total_clusters=bpb.total_clusters,
            cluster_size_bytes=bpb.cluster_size_bytes,
            free_clusters=free_clusters,
            root_directory_offset_bytes=bpb.root_dir_offset_bytes,
            is_damaged=bpb.is_backup,
            damage_notes=(
                "Loaded from backup boot sector (primary boot sector damaged)"
                if bpb.is_backup
                else ""
            ),
        )

    def recover_candidates(
        self,
        reader: ReadOnlyBlockDevice,
        base_offset: int = 0,
        include_active: bool = False,
        cancellation_token: CancellationToken | None = None,
        scan_orphaned_clusters: bool = True,
    ) -> list[RecoveryCandidate]:
        """Parse directory structures and recover files with factual status verification.

        For deleted files, evaluates the contiguous-cluster chain against the FAT allocation
        table. Overwritten clusters are detected and reported rather than recovered.
        For active files, follows the full FAT cluster chain to support fragmented files.
        """
        cfg = AppConfig()
        bpb = FatBpb.from_reader(reader, base_offset=base_offset)
        fat_table = _open_fat_table(reader, bpb, max_chain_length=cfg.max_fat_chain_length)

        walker = FatDirectoryWalker(
            reader=reader,
            bpb=bpb,
            fat_table=fat_table,
            max_entries=cfg.max_directory_entries,
        )

        located_entries = list(walker.walk_all_entries(cancellation_token=cancellation_token))
        if scan_orphaned_clusters:
            located_entries.extend(
                walker.scan_orphaned_directory_clusters(cancellation_token=cancellation_token)
            )

        candidates: list[RecoveryCandidate] = []
        cand_idx = 0

        for located in located_entries:
            if cancellation_token and cancellation_token.is_cancelled:
                break

            entry = located.entry

            # Skip directory structures (directories are container hierarchies,
            # not carved payload files)
            if entry.is_directory:
                continue

            # Skip active files if only recovering deleted files
            if not include_active and not entry.is_deleted:
                continue

            cand_idx += 1
            filename = entry.display_name
            rel_path = located.full_path
            ext = Path(filename).suffix.lstrip(".").lower()
            file_size = entry.file_size
            first_cluster = entry.first_cluster

            # Default attributes
            status: CandidateStatus
            allocation_state = (
                AllocationState.DELETED_CHAIN_ASSUMED
                if entry.is_deleted
                else AllocationState.ALLOCATED
            )
            status_reason = ""
            sha256_hash: str | None = None
            source_offset: int
            data_extents: tuple[tuple[int, int], ...] = ()

            if file_size == 0:
                # 0-byte file
                status = CandidateStatus.METADATA_RECOVERED
                allocation_state = (
                    AllocationState.UNALLOCATED if entry.is_deleted else AllocationState.ALLOCATED
                )
                source_offset = (
                    bpb.cluster_to_byte_offset(first_cluster)
                    if bpb.is_valid_cluster_num(first_cluster)
                    else bpb.first_data_byte_offset
                )
                sha256_hash = hashlib.sha256(b"").hexdigest()

            elif file_size > cfg.max_declared_file_size_bytes:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = (
                    f"Declared file size ({file_size} B) exceeds safety limit "
                    f"({cfg.max_declared_file_size_bytes} B)"
                )
                source_offset = (
                    bpb.cluster_to_byte_offset(first_cluster)
                    if bpb.is_valid_cluster_num(first_cluster)
                    else bpb.first_data_byte_offset
                )

            elif first_cluster < 2 or not bpb.is_valid_cluster_num(first_cluster):
                # Invalid first cluster for non-zero file
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = f"Invalid FAT starting cluster ({first_cluster})"
                source_offset = bpb.first_data_byte_offset

            elif entry.is_deleted:
                source_offset = bpb.cluster_to_byte_offset(first_cluster)
                clusters_needed = (file_size + bpb.cluster_size_bytes - 1) // bpb.cluster_size_bytes

                # Verify cluster range does not overflow total volume clusters
                if (first_cluster + clusters_needed - 1) >= (2 + bpb.total_clusters):
                    status = CandidateStatus.UNVERIFIED
                    allocation_state = AllocationState.DAMAGED_METADATA
                    status_reason = "Cluster range exceeds volume bounds"
                else:
                    # Contiguous chain allocation check
                    all_free, _ = fat_table.check_contiguous_chain(first_cluster, clusters_needed)
                    if not all_free:
                        # Overwritten clusters detected! Report rather than recovering
                        status = CandidateStatus.UNVERIFIED
                        allocation_state = AllocationState.OVERWRITTEN
                        status_reason = "One or more clusters allocated to active data"
                    else:
                        # Clusters are unallocated: attempt read and structural validation
                        data_extents = ((source_offset, file_size),)
                        try:
                            validator = self.registry.get_validator_for_extension(ext)
                            if validator is not None:
                                val_result = validator.validate(
                                    reader,
                                    header_offset=source_offset,
                                    max_search_bytes=max(file_size, 4096),
                                )
                                if val_result.status == CandidateStatus.STRUCTURE_VALIDATED:
                                    status = CandidateStatus.STRUCTURE_VALIDATED
                                    sha256_hash = stream_extents_sha256(reader, data_extents)
                                elif val_result.status == CandidateStatus.TRUNCATED:
                                    status = CandidateStatus.TRUNCATED
                                    sha256_hash = stream_extents_sha256(reader, data_extents)
                                else:
                                    status = CandidateStatus.UNVERIFIED
                                    status_reason = (
                                        val_result.notes or "Format structure validation failed"
                                    )
                            else:
                                # No format validator exists for this file type
                                sha256_hash = stream_extents_sha256(reader, data_extents)
                                status = CandidateStatus.METADATA_RECOVERED

                        except DeviceReadError:
                            status = CandidateStatus.PARTIALLY_READABLE
                            status_reason = "Unreadable sectors encountered"
                        except Exception as exc:
                            status = CandidateStatus.UNVERIFIED
                            status_reason = f"Validation read error: {exc}"
            else:
                # Active allocated file: follow full FAT chain to handle fragmentation
                source_offset = bpb.cluster_to_byte_offset(first_cluster)
                clusters_needed = (file_size + bpb.cluster_size_bytes - 1) // bpb.cluster_size_bytes
                clusters, is_complete = fat_table.get_cluster_chain(
                    first_cluster,
                    max_clusters=max(clusters_needed, cfg.max_fat_chain_length),
                )
                data_extents = fat_table.clusters_to_extents(clusters, bpb, file_size=file_size)
                allocation_state = AllocationState.ALLOCATED

                if not data_extents:
                    status = CandidateStatus.UNVERIFIED
                    allocation_state = AllocationState.DAMAGED_METADATA
                    status_reason = "Empty or invalid FAT cluster chain"
                else:
                    extent_bytes = sum(ln for _, ln in data_extents)
                    try:
                        sha256_hash = stream_extents_sha256(reader, data_extents)
                        if not is_complete or extent_bytes < file_size:
                            status = CandidateStatus.TRUNCATED
                            status_reason = "FAT cluster chain incomplete or truncated"
                        else:
                            status = CandidateStatus.METADATA_RECOVERED
                    except DeviceReadError:
                        status = CandidateStatus.PARTIALLY_READABLE
                        status_reason = "Unreadable sectors encountered"
                    except Exception:
                        status = CandidateStatus.METADATA_RECOVERED
                        sha256_hash = None

            if located.is_orphaned_cluster and allocation_state not in (
                AllocationState.OVERWRITTEN,
                AllocationState.ALLOCATED,
            ):
                allocation_state = AllocationState.DAMAGED_METADATA

            cand = RecoveryCandidate(
                candidate_id=f"fat-{bpb.base_offset}-{first_cluster}-{cand_idx:04d}",
                filename=filename,
                relative_path=rel_path,
                extension=ext,
                size_bytes=file_size,
                source_offset=source_offset,
                source_method=RecoverySourceMethod.METADATA,
                status=status,
                sha256_hash=sha256_hash,
                created_at=fat_iso_to_epoch(entry.created_timestamp),
                modified_at=fat_iso_to_epoch(entry.modified_timestamp),
                notes=(
                    "Recovered via FAT directory-cluster scan (folder tree incomplete)"
                    if located.is_orphaned_cluster
                    else ""
                ),
                allocation_state=allocation_state,
                status_reason=status_reason,
                data_extents=data_extents,
            )
            candidates.append(cand)

        return candidates
