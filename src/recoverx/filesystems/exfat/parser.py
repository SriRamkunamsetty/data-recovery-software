"""High-level exFAT metadata recovery parser and candidate extractor."""

import hashlib
from pathlib import Path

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
from recoverx.filesystems.exfat.bitmap import ExFatAllocationBitmap
from recoverx.filesystems.exfat.directory import ExFatDirectoryWalker
from recoverx.filesystems.exfat.entry import exfat_iso_to_epoch
from recoverx.filesystems.exfat.vbr import (
    ExFatFatReader,
    ExFatVbr,
    exfat_clusters_to_extents,
)
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice


class ExFatFileSystem(FileSystemParser):
    """Read-only exFAT metadata recovery parser."""

    def __init__(self, registry: SignatureRegistry | None = None) -> None:
        self.registry = registry or SignatureRegistry.default_registry()

    def detect(self, reader: ReadOnlyBlockDevice, base_offset: int = 0) -> bool:
        """Probe if a valid exFAT filesystem exists at base_offset."""
        try:
            ExFatVbr.from_reader(reader, base_offset=base_offset)
            return True
        except (CorruptedBootSectorError, Exception):
            return False

    def get_fs_info(
        self, reader: ReadOnlyBlockDevice, base_offset: int = 0
    ) -> FileSystemInfo | None:
        """Extract exFAT geometry and volume metadata."""
        try:
            vbr = ExFatVbr.from_reader(reader, base_offset=base_offset)
        except CorruptedBootSectorError:
            return None

        # Scan root directory entries to extract volume label and Allocation Bitmap entry
        walker = ExFatDirectoryWalker(reader=reader, vbr=vbr, max_entries=50)
        for _ in walker.walk_all_entries():
            if walker.special_root.volume_label and walker.special_root.bitmap_first_cluster > 0:
                break

        free_clusters = 0
        if walker.special_root.bitmap_first_cluster > 0:
            fat_reader = ExFatFatReader(reader=reader, vbr=vbr)
            bitmap = ExFatAllocationBitmap(
                reader=reader,
                vbr=vbr,
                bitmap_first_cluster=walker.special_root.bitmap_first_cluster,
                bitmap_length_bytes=walker.special_root.bitmap_length_bytes,
                fat_reader=fat_reader,
            )
            free_clusters = min(vbr.cluster_count, max(0, bitmap.count_free_clusters()))

        return FileSystemInfo(
            fs_type=FileSystemType.EXFAT,
            volume_label=walker.special_root.volume_label,
            total_clusters=vbr.cluster_count,
            cluster_size_bytes=vbr.cluster_size_bytes,
            free_clusters=free_clusters,
            root_directory_offset_bytes=vbr.cluster_to_byte_offset(vbr.root_cluster),
            is_damaged=vbr.is_backup,
            damage_notes=("Loaded from backup VBR (primary VBR damaged)" if vbr.is_backup else ""),
        )

    def recover_candidates(
        self,
        reader: ReadOnlyBlockDevice,
        base_offset: int = 0,
        include_active: bool = False,
        cancellation_token: CancellationToken | None = None,
        scan_orphaned_clusters: bool = True,
    ) -> list[RecoveryCandidate]:
        """Parse entry sets, verify checksums, and evaluate NoFatChain/FAT/Allocation Bitmap."""
        cfg = AppConfig()
        vbr = ExFatVbr.from_reader(reader, base_offset=base_offset)
        walker = ExFatDirectoryWalker(reader=reader, vbr=vbr, max_entries=cfg.max_directory_entries)

        # Collect all located entry sets
        located_entries = list(walker.walk_all_entries(cancellation_token=cancellation_token))
        if scan_orphaned_clusters:
            located_entries.extend(
                walker.scan_orphaned_entry_sets(cancellation_token=cancellation_token)
            )

        fat_reader = ExFatFatReader(
            reader=reader, vbr=vbr, max_chain_length=cfg.max_fat_chain_length
        )
        # Initialize Allocation Bitmap from root directory special structures
        bitmap = ExFatAllocationBitmap(
            reader=reader,
            vbr=vbr,
            bitmap_first_cluster=walker.special_root.bitmap_first_cluster,
            bitmap_length_bytes=walker.special_root.bitmap_length_bytes,
            fat_reader=fat_reader,
        )

        candidates: list[RecoveryCandidate] = []
        cand_idx = 0

        for located in located_entries:
            if cancellation_token and cancellation_token.is_cancelled:
                break

            entry_set = located.entry_set

            # Skip directory containers
            if entry_set.is_directory:
                continue

            # Skip active files if only deleted requested
            if not include_active and not entry_set.is_deleted:
                continue

            cand_idx += 1
            filename = entry_set.filename
            rel_path = located.full_path
            ext = Path(filename).suffix.lstrip(".").lower()
            file_size = entry_set.file_size
            first_cluster = entry_set.first_cluster
            vdl = (
                file_size
                if entry_set.valid_data_length is None
                else min(entry_set.valid_data_length, file_size)
            )

            status: CandidateStatus
            allocation_state = (
                AllocationState.DELETED_CHAIN_ASSUMED
                if entry_set.is_deleted
                else AllocationState.ALLOCATED
            )
            status_reason = ""
            sha256_hash: str | None = None
            source_offset: int
            data_extents: tuple[tuple[int, int], ...] = ()

            # 1. Entry-set checksum failure indicates damaged/corrupted metadata
            if not entry_set.is_checksum_valid:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = "exFAT directory entry-set checksum mismatch"
                source_offset = (
                    vbr.cluster_to_byte_offset(first_cluster)
                    if vbr.is_valid_cluster_num(first_cluster)
                    else vbr.cluster_heap_byte_offset
                )

            elif file_size > cfg.max_declared_file_size_bytes:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = (
                    f"Declared file size ({file_size} B) exceeds safety limit "
                    f"({cfg.max_declared_file_size_bytes} B)"
                )
                source_offset = (
                    vbr.cluster_to_byte_offset(first_cluster)
                    if vbr.is_valid_cluster_num(first_cluster)
                    else vbr.cluster_heap_byte_offset
                )

            elif file_size == 0:
                # 0-byte file
                status = CandidateStatus.METADATA_RECOVERED
                allocation_state = (
                    AllocationState.UNALLOCATED
                    if entry_set.is_deleted
                    else AllocationState.ALLOCATED
                )
                source_offset = (
                    vbr.cluster_to_byte_offset(first_cluster)
                    if vbr.is_valid_cluster_num(first_cluster)
                    else vbr.cluster_heap_byte_offset
                )
                sha256_hash = hashlib.sha256(b"").hexdigest()

            elif not vbr.is_valid_cluster_num(first_cluster):
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = f"Invalid exFAT starting cluster ({first_cluster})"
                source_offset = vbr.cluster_heap_byte_offset

            else:
                source_offset = vbr.cluster_to_byte_offset(first_cluster)
                clusters_needed = (file_size + vbr.cluster_size_bytes - 1) // vbr.cluster_size_bytes

                if entry_set.no_fat_chain:
                    if (first_cluster + clusters_needed - 1) >= (2 + vbr.cluster_count):
                        status = CandidateStatus.UNVERIFIED
                        allocation_state = AllocationState.DAMAGED_METADATA
                        status_reason = "Cluster range exceeds volume bounds"
                        clusters: list[int] = []
                        chain_complete = False
                    else:
                        clusters = list(range(first_cluster, first_cluster + clusters_needed))
                        chain_complete = True
                else:
                    clusters, fat_eoc = fat_reader.get_cluster_chain(
                        first_cluster,
                        max_clusters=max(clusters_needed, cfg.max_fat_chain_length),
                    )
                    if len(clusters) > clusters_needed:
                        clusters = clusters[:clusters_needed]
                    chain_complete = len(clusters) == clusters_needed and (
                        fat_eoc or (entry_set.is_deleted and clusters_needed == 1)
                    )

                if not clusters:
                    if not status_reason:
                        status = CandidateStatus.UNVERIFIED
                        allocation_state = AllocationState.DAMAGED_METADATA
                        status_reason = "Empty or invalid exFAT cluster chain"
                elif entry_set.is_deleted:
                    # Check Allocation Bitmap for EVERY cluster in the chain
                    all_free, _ = bitmap.check_cluster_list_unallocated(clusters)
                    if not all_free:
                        status = CandidateStatus.UNVERIFIED
                        allocation_state = AllocationState.OVERWRITTEN
                        status_reason = "Target clusters marked allocated in Allocation Bitmap"
                    else:
                        data_extents = exfat_clusters_to_extents(
                            clusters, vbr, file_size, valid_data_length=vdl
                        )
                        try:
                            if not chain_complete:
                                sha256_hash = stream_extents_sha256(reader, data_extents)
                                status = CandidateStatus.TRUNCATED
                                status_reason = "exFAT FAT cluster chain incomplete or truncated"
                            else:
                                validator = self.registry.get_validator_for_extension(ext)
                                if validator is not None:
                                    if len(data_extents) == 1 and data_extents[0][0] >= 0:
                                        val_result = validator.validate(
                                            reader,
                                            header_offset=source_offset,
                                            max_search_bytes=max(file_size, 4096),
                                        )
                                    else:
                                        extent_dev = ExtentBlockDevice(reader, data_extents)
                                        try:
                                            val_result = validator.validate(
                                                extent_dev,
                                                header_offset=0,
                                                max_search_bytes=max(file_size, 4096),
                                            )
                                        finally:
                                            extent_dev.close()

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
                                    sha256_hash = stream_extents_sha256(reader, data_extents)
                                    status = CandidateStatus.METADATA_RECOVERED
                        except DeviceReadError:
                            status = CandidateStatus.PARTIALLY_READABLE
                            status_reason = "Unreadable sectors encountered"
                        except Exception as exc:
                            status = CandidateStatus.UNVERIFIED
                            status_reason = f"Validation read error: {exc}"
                else:
                    # Active file
                    allocation_state = AllocationState.ALLOCATED
                    data_extents = exfat_clusters_to_extents(
                        clusters, vbr, file_size, valid_data_length=vdl
                    )
                    try:
                        sha256_hash = stream_extents_sha256(reader, data_extents)
                        if not chain_complete:
                            status = CandidateStatus.TRUNCATED
                            status_reason = "exFAT FAT cluster chain incomplete or truncated"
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
                candidate_id=f"exfat-{vbr.base_offset}-{first_cluster}-{cand_idx:04d}",
                filename=filename,
                relative_path=rel_path,
                extension=ext,
                size_bytes=file_size,
                source_offset=source_offset,
                source_method=RecoverySourceMethod.METADATA,
                status=status,
                sha256_hash=sha256_hash,
                created_at=exfat_iso_to_epoch(entry_set.created_timestamp),
                modified_at=exfat_iso_to_epoch(entry_set.modified_timestamp),
                notes=(
                    "Recovered via exFAT entry-set scan (folder tree incomplete)"
                    if located.is_orphaned_cluster
                    else ""
                ),
                allocation_state=allocation_state,
                status_reason=status_reason,
                data_extents=data_extents,
            )
            candidates.append(cand)

        return candidates
