"""NTFS filesystem parser, MFT metadata extraction, and deleted file candidate recovery."""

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
)
from recoverx.filesystems.ntfs.attributes import (
    AttributeType,
    NtfsNonResidentAttribute,
    NtfsResidentAttribute,
    filetime_to_epoch,
)
from recoverx.filesystems.ntfs.bitmap import NtfsBitmap
from recoverx.filesystems.ntfs.boot import NtfsBootSector
from recoverx.filesystems.ntfs.data_recovery import (
    CompressedNtfsBlockDevice,
    NtfsDataStreamReader,
)
from recoverx.filesystems.ntfs.directory import NtfsPathResolver
from recoverx.filesystems.ntfs.lznt1 import Lznt1DecompressionError
from recoverx.filesystems.ntfs.mft import MftReader
from recoverx.filesystems.ntfs.mft_record import MftRecord
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice


def _extract_ntfs_timestamps(record: MftRecord) -> tuple[float | None, float | None]:
    """Extract (created_at, modified_at) epoch seconds from $STANDARD_INFORMATION or $FILE_NAME."""
    created_raw = 0
    modified_raw = 0
    if record.standard_info is not None:
        created_raw = record.standard_info.creation_time
        modified_raw = record.standard_info.modification_time

    fn = record.best_file_name
    if fn is not None:
        if created_raw <= 0:
            created_raw = fn.creation_time
        if modified_raw <= 0:
            modified_raw = fn.modification_time

    return filetime_to_epoch(created_raw), filetime_to_epoch(modified_raw)


class NtfsFileSystem(FileSystemParser):
    """Read-only NTFS metadata parser and candidate recovery engine."""

    def __init__(self, registry: SignatureRegistry | None = None) -> None:
        self.registry = registry or SignatureRegistry.default_registry()

    def detect(self, reader: ReadOnlyBlockDevice, base_offset: int = 0) -> bool:
        """Probe if a valid NTFS boot sector exists at the specified base offset."""
        try:
            boot = NtfsBootSector.from_reader(reader, base_offset=base_offset)
            return boot.oem_id == b"NTFS    "
        except (CorruptedBootSectorError, Exception):
            return False

    def get_fs_info(
        self, reader: ReadOnlyBlockDevice, base_offset: int = 0
    ) -> FileSystemInfo | None:
        """Extract high-level geometry and volume metadata from the NTFS boot sector."""
        try:
            boot = NtfsBootSector.from_reader(reader, base_offset=base_offset)
        except Exception:
            return None

        # Attempt to extract volume label from $Volume (MFT record 3) and free clusters from $Bitmap
        volume_label: str | None = None
        free_clusters = 0
        try:
            mft_reader = MftReader(reader, boot)
            rec3 = mft_reader.read_record(3)
            if rec3 is not None:
                for attr in rec3.attributes:
                    if (
                        attr.attr_type == AttributeType.VOLUME_NAME
                        and isinstance(attr, NtfsResidentAttribute)
                        and attr.data
                    ):
                        volume_label = attr.data.decode("utf-16le", errors="replace")
                        break
            bitmap = NtfsBitmap(reader, boot, mft_reader)
            free_clusters = min(boot.total_clusters, max(0, bitmap.count_free_clusters()))
        except Exception:
            pass

        return FileSystemInfo(
            fs_type=FileSystemType.NTFS,
            volume_label=volume_label or "",
            total_clusters=boot.total_clusters,
            cluster_size_bytes=boot.cluster_size,
            free_clusters=free_clusters,
            root_directory_offset_bytes=boot.mft_byte_offset,
            is_damaged=boot.is_backup,
            damage_notes=(
                "Loaded from backup boot sector (primary boot sector damaged)"
                if boot.is_backup
                else ""
            ),
        )

    def _merge_extension_records(
        self,
        all_records: list[MftRecord],
        mft_reader: MftReader,
    ) -> None:
        """Merge extension MFT records (base_record_ref != 0) into their base records."""
        records_by_num: dict[int, MftRecord] = {
            r.record_number: r for r in all_records if r.record_number >= 0
        }

        # 1. Direct reverse link via base_record_ref on scanned/iterated extension records
        for rec in all_records:
            if rec.is_base_record:
                continue
            base_idx = rec.base_record_index
            base_rec = records_by_num.get(base_idx)
            if base_rec is None or not base_rec.is_base_record:
                continue
            ext_seq = rec.base_record_sequence
            if (
                ext_seq == 0
                or base_rec.sequence_number == 0
                or base_rec.sequence_number == ext_seq
                or (base_rec.is_deleted and base_rec.sequence_number in (ext_seq, ext_seq + 1))
            ):
                base_rec.merge_extension_record(rec)

        # 2. Forward link via $ATTRIBUTE_LIST (0x20) on base records
        for base_rec in all_records:
            if not base_rec.is_base_record:
                continue
            attr_list = mft_reader.load_attribute_list(base_rec)
            if not attr_list:
                continue
            seen_ext: set[int] = {base_rec.record_number}
            for entry in attr_list:
                ext_idx = entry.mft_record_index
                if ext_idx in seen_ext:
                    continue
                seen_ext.add(ext_idx)
                ext_rec = records_by_num.get(ext_idx)
                if ext_rec is None and mft_reader.has_valid_record_zero:
                    ext_rec = mft_reader.read_record(ext_idx)
                    if ext_rec is not None:
                        records_by_num[ext_idx] = ext_rec
                if (
                    ext_rec is not None
                    and not ext_rec.is_base_record
                    and ext_rec.base_record_index == base_rec.record_number
                ):
                    base_rec.merge_extension_record(ext_rec)

    def recover_candidates(
        self,
        reader: ReadOnlyBlockDevice,
        base_offset: int = 0,
        include_active: bool = False,
        cancellation_token: CancellationToken | None = None,
    ) -> list[RecoveryCandidate]:
        """Traverse MFT records and return candidate files with factual statuses.

        Args:
            reader: Read-only block device.
            base_offset: Partition start offset in bytes.
            include_active: If True, include allocated/active files in addition to deleted.
            cancellation_token: Optional cancellation token.

        Returns:
            List of RecoveryCandidate objects with honest factual statuses.
        """
        boot = NtfsBootSector.from_reader(reader, base_offset=base_offset)
        mft_reader = MftReader(reader, boot)
        bitmap = NtfsBitmap(reader, boot, mft_reader)
        path_resolver = NtfsPathResolver()
        stream_reader = NtfsDataStreamReader(reader, boot)

        # First pass: collect all records from $MFT when Record 0 (or $MFTMirr) is intact
        all_records: list[MftRecord] = []
        if mft_reader.has_valid_record_zero:
            for record in mft_reader.iter_records(cancellation_token=cancellation_token):
                if cancellation_token and cancellation_token.is_cancelled:
                    break
                all_records.append(record)

        # Fallback MFT signature scan when record 0 / MFT start is damaged
        has_user_files = any(
            not r.is_directory and r.is_base_record and r.record_number >= 16 for r in all_records
        )
        if not mft_reader.has_valid_record_zero or not has_user_files:
            seen_nums = {r.record_number for r in all_records if r.record_number >= 0}
            seen_offsets = {r.mft_byte_offset for r in all_records if r.mft_byte_offset is not None}
            for scanned_rec in mft_reader.scan_signature_records(
                cancellation_token=cancellation_token
            ):
                if (
                    scanned_rec.mft_byte_offset is not None
                    and scanned_rec.mft_byte_offset in seen_offsets
                ):
                    continue
                if scanned_rec.record_number >= 0 and scanned_rec.record_number in seen_nums:
                    continue
                if scanned_rec.record_number >= 0:
                    seen_nums.add(scanned_rec.record_number)
                if scanned_rec.mft_byte_offset is not None:
                    seen_offsets.add(scanned_rec.mft_byte_offset)
                all_records.append(scanned_rec)

        # Merge extension records ($ATTRIBUTE_LIST / base_record_ref) before path & candidate pass
        self._merge_extension_records(all_records, mft_reader)

        for record in all_records:
            if record.is_directory and record.is_base_record:
                path_resolver.register_record(record)

        candidates: list[RecoveryCandidate] = []
        cand_idx = 0
        max_declared = AppConfig().max_declared_file_size_bytes

        for record in all_records:
            if cancellation_token and cancellation_token.is_cancelled:
                break

            # Never emit extension MFT records as duplicate / 0-byte candidates
            if not record.is_base_record:
                continue

            # Skip directory containers
            if record.is_directory:
                continue

            # Skip active/deleted system files (records 0-15) unless include_active=True
            if 0 <= record.record_number < 16 and not include_active:
                continue

            # Filter active vs deleted
            if not include_active and not record.is_deleted:
                continue

            fn = record.best_file_name
            filename = fn.name if fn is not None else f"file_{record.record_number}"
            # Skip hidden system references with empty names
            if not filename or filename in (".", ".."):
                continue

            cand_idx += 1
            rel_path = path_resolver.resolve_path(record)
            ext = Path(filename).suffix.lstrip(".").lower()
            file_size = record.data_size
            created_at, modified_at = _extract_ntfs_timestamps(record)

            status: CandidateStatus
            allocation_state = (
                AllocationState.DELETED_CHAIN_ASSUMED
                if record.is_deleted
                else AllocationState.ALLOCATED
            )
            status_reason = ""
            sha256_hash: str | None = None
            source_offset: int
            data_extents: tuple[tuple[int, int], ...] = ()
            resident_mft_offset: int | None = None
            resident_sector_size: int = boot.bytes_per_sector
            ntfs_compression_unit = 0
            ntfs_cluster_size = 0
            ntfs_initialized_size: int | None = None

            data_attr = record.data_attribute

            # 0. Explicit refusal for EFS-encrypted files (M22)
            if record.is_encrypted:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.UNRECOVERABLE
                status_reason = "EFS-encrypted NTFS files cannot be decrypted without user keys"
                source_offset = boot.base_offset

            # 0b. Enforce declared file size safety ceiling (M24)
            elif file_size > max_declared:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = (
                    f"Declared file size ({file_size} B) exceeds safety limit ({max_declared} B)"
                )
                source_offset = boot.base_offset

            # 1. Zero-byte files
            elif file_size == 0 or data_attr is None:
                status = CandidateStatus.METADATA_RECOVERED
                allocation_state = (
                    AllocationState.UNALLOCATED if record.is_deleted else AllocationState.ALLOCATED
                )
                source_offset = boot.base_offset
                sha256_hash = hashlib.sha256(b"").hexdigest()

            # 2. Resident files: data is stored directly in the MFT record
            elif isinstance(data_attr, NtfsResidentAttribute):
                mft_off = (
                    record.data_record_mft_offset
                    if record.data_record_mft_offset is not None
                    else (
                        record.mft_byte_offset
                        if record.mft_byte_offset is not None
                        else mft_reader.record_to_byte_offset(record.record_number)
                    )
                )
                content = data_attr.data[
                    : min(file_size, data_attr.value_length, len(data_attr.data))
                ]
                source_offset = mft_off if mft_off is not None else boot.base_offset
                resident_mft_offset = mft_off
                sha256_hash = hashlib.sha256(content).hexdigest()

                if record.is_deleted:
                    validator = self.registry.get_validator_for_extension(ext)
                    if validator is not None:
                        status, status_reason = self._validate_content_buffer(
                            content, ext, validator
                        )
                    else:
                        status = CandidateStatus.METADATA_RECOVERED
                else:
                    status = CandidateStatus.METADATA_RECOVERED
                    allocation_state = AllocationState.ALLOCATED

            # 3. Non-resident files: data is allocated across clusters
            elif isinstance(data_attr, NtfsNonResidentAttribute):
                if not data_attr.data_runs:
                    status = CandidateStatus.UNVERIFIED
                    allocation_state = AllocationState.DAMAGED_METADATA
                    status_reason = "Empty or corrupt NTFS non-resident data runs"
                    source_offset = boot.base_offset
                else:
                    first_run = data_attr.data_runs[0]
                    source_offset = (
                        boot.lcn_to_byte_offset(first_run.lcn)
                        if not first_run.is_sparse and data_attr.initialized_size > 0
                        else boot.base_offset
                    )

                    if record.is_compressed:
                        try:
                            ntfs_compression_unit = stream_reader.compression_unit_clusters(record)
                        except Lznt1DecompressionError as exc:
                            status = CandidateStatus.UNVERIFIED
                            allocation_state = AllocationState.DAMAGED_METADATA
                            status_reason = str(exc)
                            ntfs_compression_unit = 0
                        else:
                            ntfs_cluster_size = boot.cluster_size
                            ntfs_initialized_size = data_attr.initialized_size
                            data_extents = stream_reader.build_data_extents(record)

                            if record.is_deleted:
                                all_unallocated, _ = bitmap.check_runs_unallocated(
                                    data_attr.data_runs
                                )
                                if not all_unallocated:
                                    status = CandidateStatus.UNVERIFIED
                                    allocation_state = AllocationState.OVERWRITTEN
                                    status_reason = "Clusters reallocated in NTFS $Bitmap"
                                else:
                                    sha256_hash = stream_reader.compute_stream_sha256(record)
                                    if sha256_hash is None:
                                        status = CandidateStatus.UNVERIFIED
                                        allocation_state = AllocationState.DAMAGED_METADATA
                                        status_reason = (
                                            "NTFS LZNT1 compressed stream failed decompression"
                                        )
                                    else:
                                        validator = self.registry.get_validator_for_extension(ext)
                                        if validator is not None:
                                            status, status_reason = (
                                                self._validate_compressed_extents(
                                                    reader=reader,
                                                    data_extents=data_extents,
                                                    cluster_size=ntfs_cluster_size,
                                                    cu_clusters=ntfs_compression_unit,
                                                    file_size=file_size,
                                                    initialized_size=ntfs_initialized_size,
                                                    validator=validator,
                                                )
                                            )
                                        else:
                                            status = CandidateStatus.METADATA_RECOVERED
                            else:
                                allocation_state = AllocationState.ALLOCATED
                                try:
                                    sha256_hash = stream_reader.compute_stream_sha256(record)
                                except Exception:
                                    sha256_hash = None
                                if sha256_hash is None:
                                    status = CandidateStatus.UNVERIFIED
                                    status_reason = (
                                        "NTFS LZNT1 compressed stream failed decompression"
                                    )
                                else:
                                    status = CandidateStatus.METADATA_RECOVERED
                    else:
                        data_extents = stream_reader.build_data_extents(record)

                        if record.is_deleted:
                            # Check $Bitmap: have these clusters been reallocated/overwritten?
                            all_unallocated, _ = bitmap.check_runs_unallocated(data_attr.data_runs)
                            if not all_unallocated:
                                status = CandidateStatus.UNVERIFIED
                                allocation_state = AllocationState.OVERWRITTEN
                                status_reason = "Clusters reallocated in NTFS $Bitmap"
                            else:
                                sha256_hash = stream_reader.compute_stream_sha256(record)
                                validator = self.registry.get_validator_for_extension(ext)
                                if validator is not None:
                                    status, status_reason = self._validate_extents(
                                        reader, data_extents, file_size, validator
                                    )
                                else:
                                    status = CandidateStatus.METADATA_RECOVERED
                        else:
                            status = CandidateStatus.METADATA_RECOVERED
                            allocation_state = AllocationState.ALLOCATED
                            try:
                                sha256_hash = stream_reader.compute_stream_sha256(record)
                            except Exception:
                                sha256_hash = None
            else:
                status = CandidateStatus.UNVERIFIED
                allocation_state = AllocationState.DAMAGED_METADATA
                status_reason = "Unsupported or damaged $DATA attribute"
                source_offset = boot.base_offset

            if record.is_scanned_fallback and allocation_state not in (
                AllocationState.OVERWRITTEN,
                AllocationState.ALLOCATED,
                AllocationState.UNRECOVERABLE,
            ):
                allocation_state = AllocationState.DAMAGED_METADATA

            candidates.append(
                RecoveryCandidate(
                    candidate_id=f"ntfs_{record.record_number}_{cand_idx}",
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
                    notes=(
                        f"NTFS MFT record {record.record_number} (signature scan)"
                        if record.is_scanned_fallback
                        else f"NTFS MFT record {record.record_number}"
                    ),
                    allocation_state=allocation_state,
                    status_reason=status_reason,
                    data_extents=data_extents,
                    resident_mft_offset=resident_mft_offset,
                    resident_sector_size=resident_sector_size,
                    ntfs_compression_unit=ntfs_compression_unit,
                    ntfs_cluster_size=ntfs_cluster_size,
                    ntfs_initialized_size=ntfs_initialized_size,
                )
            )

        return candidates

    def _run_validator_on_device(
        self,
        dev: ReadOnlyBlockDevice,
        max_search_bytes: int,
        validator: Any,
    ) -> tuple[CandidateStatus, str]:
        """Execute a structural validator against a read-only block device and close it."""
        try:
            val_res = validator.validate(
                dev,
                header_offset=0,
                max_search_bytes=max_search_bytes,
            )
            if val_res.status == CandidateStatus.STRUCTURE_VALIDATED:
                return CandidateStatus.STRUCTURE_VALIDATED, ""
            if val_res.status == CandidateStatus.TRUNCATED:
                return CandidateStatus.TRUNCATED, val_res.notes or ""
            return CandidateStatus.UNVERIFIED, val_res.notes or "Format structure validation failed"
        except Exception as exc:
            return CandidateStatus.UNVERIFIED, f"Format validation exception: {exc}"
        finally:
            dev.close()

    def _validate_extents(
        self,
        reader: ReadOnlyBlockDevice,
        data_extents: tuple[tuple[int, int], ...],
        file_size: int,
        validator: Any,
    ) -> tuple[CandidateStatus, str]:
        """Validate non-resident extents directly via a zero-copy ExtentBlockDevice."""
        if not data_extents or file_size <= 0:
            return CandidateStatus.METADATA_RECOVERED, ""

        extent_dev = ExtentBlockDevice(reader, data_extents)
        return self._run_validator_on_device(extent_dev, max(file_size, 4096), validator)

    def _validate_compressed_extents(
        self,
        reader: ReadOnlyBlockDevice,
        data_extents: tuple[tuple[int, int], ...],
        cluster_size: int,
        cu_clusters: int,
        file_size: int,
        initialized_size: int | None,
        validator: Any,
    ) -> tuple[CandidateStatus, str]:
        """Validate compressed non-resident extents via a streaming CompressedNtfsBlockDevice."""
        if not data_extents or file_size <= 0:
            return CandidateStatus.METADATA_RECOVERED, ""

        comp_dev = CompressedNtfsBlockDevice(
            reader=reader,
            extents=data_extents,
            cluster_size=cluster_size,
            cu_clusters=cu_clusters,
            real_size=file_size,
            initialized_size=initialized_size,
        )
        return self._run_validator_on_device(comp_dev, max(file_size, 4096), validator)

    def _validate_content_buffer(
        self,
        content: bytes,
        extension: str,
        validator: Any,
    ) -> tuple[CandidateStatus, str]:
        """Validate carved buffer using a temporary in-memory block device."""
        if not content:
            return CandidateStatus.METADATA_RECOVERED, ""

        from recoverx.infrastructure.storage.memory import MemoryBlockDevice

        temp_dev = MemoryBlockDevice(data=content)
        return self._run_validator_on_device(temp_dev, len(content), validator)
