"""Scan coordinator implementing the full 10-step forensic recovery orchestration."""

import logging
import time
from collections.abc import Callable
from typing import Any

from recoverx.carving.scanner import CarvingScanner
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.device import DeviceIdentity
from recoverx.domain.enums import CandidateStatus, DeviceTriageStatus, RecoverySourceMethod
from recoverx.domain.partition import PartitionInfo
from recoverx.domain.scan import ScanProgress
from recoverx.domain.session import (
    CancellationToken,
    DeviceTriageResult,
)
from recoverx.filesystems.exfat.parser import ExFatFileSystem
from recoverx.filesystems.ext4.parser import Ext4FileSystem
from recoverx.filesystems.fat.parser import FatFileSystem
from recoverx.filesystems.ntfs.parser import NtfsFileSystem
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice
from recoverx.partitions.analyzer import PartitionAnalyzer

logger = logging.getLogger(__name__)

ScanProgressCallback = Callable[[ScanProgress], None]


class ScanCoordinatorResult:
    """Consolidated result produced by ScanCoordinator."""

    def __init__(
        self,
        source_identity: DeviceIdentity,
        triage_result: DeviceTriageResult,
        partitions: list[PartitionInfo],
        candidates: list[RecoveryCandidate],
        elapsed_seconds: float,
        carving_executed: bool,
        imaging_recommended: bool,
        warnings: list[str] | None = None,
    ) -> None:
        self.source_identity = source_identity
        self.triage_result = triage_result
        self.partitions = partitions
        self.candidates = candidates
        self.elapsed_seconds = elapsed_seconds
        self.carving_executed = carving_executed
        self.imaging_recommended = imaging_recommended
        self.warnings: list[str] = list(warnings) if warnings else []


class ScanCoordinator:
    """Orchestrates forensic scanning across triage, partitions, metadata, and carving.

    Section 12 of MASTER_PROMPT.md:
    1. Validate and identify the source (identity record, revalidation).
    2. Triage (section 5).
    3. If read errors or instability: recommend imaging first and warn against repeated scans.
    4. Analyze partitions (section 6).
    5. Run metadata recovery for supported filesystems.
    6. Offer carving with plain explanation. Deep scan NEVER starts without an explicit request.
    7. Merge and deduplicate without losing metadata (names, paths, timestamps).
    8. Validate candidates.
    9. Present findings with factual statuses.
    10. Handoff to recovery.
    """

    def __init__(self) -> None:
        from recoverx.services.device_triage_service import DeviceTriageService

        self.triage_service = DeviceTriageService()
        self.fat_parser = FatFileSystem()
        self.exfat_parser = ExFatFileSystem()
        self.ntfs_parser = NtfsFileSystem()
        self.ext4_parser = Ext4FileSystem()

    def coordinate_scan(
        self,
        device: ReadOnlyBlockDevice,
        expected_identity: DeviceIdentity | None = None,
        enable_carving: bool = False,
        scan_lost_volumes: bool = True,
        progress_callback: ScanProgressCallback | None = None,
        cancellation_token: CancellationToken | None = None,
        workers: int = 1,
        readahead_chunks: int = 4,
        enable_fragment_reassembly: bool = False,
        allow_encrypted_carving: bool = False,
        include_active: bool = False,
        chunk_size_bytes: int = 1024 * 1024,
        overlap_bytes: int | None = None,
    ) -> ScanCoordinatorResult:
        """Execute the coordinated recovery scan workflow."""
        start_time = time.time()
        token = cancellation_token or CancellationToken()
        last_bad_sectors = 0

        def emit_progress(
            phase: str,
            scanned: int,
            total: int,
            found: int,
            curr_sec: int = 0,
            bad_sectors: int = 0,
        ) -> None:
            if progress_callback is not None:
                progress = ScanProgress(
                    phase=phase,
                    bytes_scanned=scanned,
                    total_bytes=total,
                    elapsed_seconds=time.time() - start_time,
                    candidates_found=found,
                    bad_sectors_found=bad_sectors,
                    current_sector=curr_sec,
                )
                progress_callback(progress)

        # -------------------------------------------------------------
        # Step 1: Validate and identify the source
        # -------------------------------------------------------------
        emit_progress("validating_source", 0, device.size_bytes, 0)
        token.check_cancelled()

        current_identity = device.identity
        if expected_identity is not None and not expected_identity.matches(current_identity):
            raise ValueError(
                f"Source device identity mismatch: expected {expected_identity.disk_identifier}, "
                f"got {current_identity.disk_identifier}"
            )

        # -------------------------------------------------------------
        # Step 2: Triage
        # -------------------------------------------------------------
        emit_progress("triage", 0, device.size_bytes, 0)
        token.check_cancelled()

        triage_result = self.triage_service.triage_device(device)
        logger.info(
            "Triage result for %s: %s", device.identity.disk_identifier, triage_result.status.value
        )

        # -------------------------------------------------------------
        # Step 3: Check stability / imaging recommendation & scan eligibility
        # -------------------------------------------------------------
        warnings: list[str] = []
        imaging_recommended = (
            triage_result.recommend_imaging
            or triage_result.status == DeviceTriageStatus.READABLE_WITH_ERRORS
        )
        if imaging_recommended:
            instability_msg = (
                "Source media instability detected. Recommending raw disk imaging prior to scan."
            )
            logger.warning(instability_msg)
            warnings.append(instability_msg)

        if not triage_result.can_scan and not (
            allow_encrypted_carving and triage_result.status == DeviceTriageStatus.ENCRYPTED_VOLUME
        ):
            halt_msg = (
                f"Scan halted by device triage ({triage_result.status.value}): "
                f"{triage_result.explanation} "
                f"Recommended action: {triage_result.recommended_action}"
            )
            logger.warning(halt_msg)
            warnings.append(halt_msg)
            elapsed = time.time() - start_time
            emit_progress("completed", 0, device.size_bytes, 0)
            return ScanCoordinatorResult(
                source_identity=current_identity,
                triage_result=triage_result,
                partitions=[],
                candidates=[],
                elapsed_seconds=elapsed,
                carving_executed=False,
                imaging_recommended=imaging_recommended,
                warnings=warnings,
            )

        # -------------------------------------------------------------
        # Step 4: Analyze partitions
        # -------------------------------------------------------------
        emit_progress("analyzing_partitions", 0, device.size_bytes, 0)
        token.check_cancelled()

        part_analysis = PartitionAnalyzer.analyze(device, force_lost_volume_scan=scan_lost_volumes)
        all_partitions = list(part_analysis.partitions)
        seen_start_sectors = {p.start_sector for p in all_partitions}
        for vc in part_analysis.volume_candidates:
            if vc.start_sector in seen_start_sectors:
                continue
            seen_start_sectors.add(vc.start_sector)
            all_partitions.append(
                PartitionInfo(
                    partition_number=len(all_partitions) + 1,
                    start_sector=vc.start_sector,
                    sector_count=vc.sector_count,
                    sector_size=vc.sector_size,
                    partition_type_or_guid=str(vc.filesystem_type),
                    name=f"Lost Volume ({vc.detection_source})",
                )
            )

        # -------------------------------------------------------------
        # Step 5: Run metadata recovery for supported filesystems
        # -------------------------------------------------------------
        emit_progress("metadata_recovery", 0, device.size_bytes, 0)
        token.check_cancelled()

        metadata_candidates: list[RecoveryCandidate] = []

        if all_partitions:
            for part in all_partitions:
                token.check_cancelled()
                sub = PartitionAnalyzer.create_subdevice(device, part)
                try:
                    part_candidates = self._recover_device_metadata(
                        sub, include_active=include_active
                    )
                    rebased = self._rebase_candidates(part_candidates, part.start_offset_bytes)
                    metadata_candidates.extend(rebased)
                finally:
                    sub.close()
        else:
            # Unpartitioned device / superfloppy check
            metadata_candidates.extend(
                self._recover_device_metadata(device, include_active=include_active)
            )

        emit_progress("metadata_completed", 0, device.size_bytes, len(metadata_candidates))
        token.check_cancelled()

        # -------------------------------------------------------------
        # Step 6: Offer carving (Deep scan NEVER starts without explicit request)
        # -------------------------------------------------------------
        carved_candidates: list[RecoveryCandidate] = []
        carving_executed = False

        if enable_carving:
            carving_executed = True
            emit_progress("deep_carving", 0, device.size_bytes, len(metadata_candidates))

            def carving_progress_adapter(p: Any) -> None:
                nonlocal last_bad_sectors
                token.check_cancelled()
                last_bad_sectors = p.bad_sectors_found
                emit_progress(
                    "deep_carving",
                    p.bytes_scanned,
                    p.total_bytes,
                    len(metadata_candidates) + p.candidates_found,
                    p.current_sector,
                    bad_sectors=p.bad_sectors_found,
                )

            from recoverx.carving.scanner import CancellationToken as CarvingToken

            carving_token = CarvingToken()
            if token.is_cancelled:
                carving_token.cancel()

            scanner = CarvingScanner(
                chunk_size_bytes=chunk_size_bytes,
                overlap_bytes=overlap_bytes,
                progress_callback=carving_progress_adapter,
                workers=workers,
                readahead_chunks=readahead_chunks,
                enable_fragment_reassembly=enable_fragment_reassembly,
            )
            carved_candidates = scanner.scan(device, token=carving_token)

        # -------------------------------------------------------------
        # Step 7: Merge and deduplicate candidates
        # -------------------------------------------------------------
        emit_progress(
            "merging",
            device.size_bytes,
            device.size_bytes,
            len(metadata_candidates) + len(carved_candidates),
            bad_sectors=last_bad_sectors,
        )
        merged_candidates = self._merge_and_deduplicate(metadata_candidates, carved_candidates)

        # -------------------------------------------------------------
        # Step 8 & 9: Present findings with factual statuses
        # -------------------------------------------------------------
        elapsed = time.time() - start_time
        emit_progress(
            "completed",
            device.size_bytes,
            device.size_bytes,
            len(merged_candidates),
            bad_sectors=last_bad_sectors,
        )

        return ScanCoordinatorResult(
            source_identity=current_identity,
            triage_result=triage_result,
            partitions=all_partitions,
            candidates=merged_candidates,
            elapsed_seconds=elapsed,
            carving_executed=carving_executed,
            imaging_recommended=imaging_recommended,
            warnings=warnings,
        )

    def _recover_device_metadata(
        self, target_device: ReadOnlyBlockDevice, include_active: bool = False
    ) -> list[RecoveryCandidate]:
        """Probe supported filesystems on a device/partition and recover metadata candidates."""
        for parser in (self.fat_parser, self.exfat_parser, self.ntfs_parser, self.ext4_parser):
            if parser.detect(target_device):
                return parser.recover_candidates(target_device, include_active=include_active)
        return []

    def _rebase_candidates(
        self, candidates: list[RecoveryCandidate], base_offset: int
    ) -> list[RecoveryCandidate]:
        """Adjust candidate source offsets relative to the whole block device."""
        if base_offset == 0:
            return candidates

        rebased: list[RecoveryCandidate] = []
        for c in candidates:
            rebased_extents = tuple(
                (off + base_offset if off >= 0 else -1, ln) for off, ln in c.data_extents
            )
            rebased_mft_off = (
                c.resident_mft_offset + base_offset if c.resident_mft_offset is not None else None
            )
            rebased.append(
                RecoveryCandidate(
                    candidate_id=c.candidate_id,
                    filename=c.filename,
                    relative_path=c.relative_path,
                    extension=c.extension,
                    size_bytes=c.size_bytes,
                    source_offset=c.source_offset + base_offset,
                    source_method=c.source_method,
                    status=c.status,
                    sha256_hash=c.sha256_hash,
                    created_at=c.created_at,
                    modified_at=c.modified_at,
                    notes=c.notes,
                    allocation_state=c.allocation_state,
                    status_reason=c.status_reason,
                    data_extents=rebased_extents,
                    resident_mft_offset=rebased_mft_off,
                    resident_sector_size=c.resident_sector_size,
                )
            )
        return rebased

    def _merge_and_deduplicate(
        self,
        metadata_candidates: list[RecoveryCandidate],
        carved_candidates: list[RecoveryCandidate],
    ) -> list[RecoveryCandidate]:
        """Merge metadata and carved candidates without losing filenames, paths, or timestamps.

        Groups metadata entries by (source_offset, filename, size_bytes) and bucketed list per
        source_offset so multiple distinct entries sharing an offset (e.g. 0-byte files) are never
        silently dropped.
        """
        meta_by_offset: dict[int, list[RecoveryCandidate]] = {}
        seen_meta_keys: set[tuple[int, str, int]] = set()
        for c in metadata_candidates:
            key = (c.source_offset, c.filename, c.size_bytes)
            if key in seen_meta_keys:
                continue
            seen_meta_keys.add(key)
            meta_by_offset.setdefault(c.source_offset, []).append(c)

        carved_by_offset: dict[int, RecoveryCandidate] = {}
        for c in carved_candidates:
            carved_by_offset.setdefault(c.source_offset, c)

        merged_list: list[RecoveryCandidate] = []
        consumed_carved_offsets: set[int] = set()

        for offset, meta_list in meta_by_offset.items():
            carved_match = carved_by_offset.get(offset)
            merge_target: RecoveryCandidate | None = None
            if carved_match is not None:
                # Match non-zero metadata candidate first (or 0-byte only if carved is also 0-byte)
                merge_target = next((m for m in meta_list if m.size_bytes > 0), None)
                if merge_target is None and carved_match.size_bytes == 0 and meta_list:
                    merge_target = meta_list[0]

            for meta_cand in meta_list:
                if carved_match is not None and meta_cand is merge_target:
                    consumed_carved_offsets.add(offset)
                    new_status = meta_cand.status
                    if carved_match.status == CandidateStatus.STRUCTURE_VALIDATED:
                        new_status = CandidateStatus.STRUCTURE_VALIDATED

                    merged_list.append(
                        RecoveryCandidate(
                            candidate_id=meta_cand.candidate_id,
                            filename=meta_cand.filename,
                            relative_path=meta_cand.relative_path,
                            extension=meta_cand.extension or carved_match.extension,
                            size_bytes=meta_cand.size_bytes or carved_match.size_bytes,
                            source_offset=meta_cand.source_offset,
                            source_method=RecoverySourceMethod.BOTH,
                            status=new_status,
                            sha256_hash=meta_cand.sha256_hash or carved_match.sha256_hash,
                            created_at=meta_cand.created_at,
                            modified_at=meta_cand.modified_at,
                            notes=(
                                f"{meta_cand.notes}; Carving validated: {carved_match.status.value}"
                                if meta_cand.notes
                                else f"Carving validated: {carved_match.status.value}"
                            ),
                            allocation_state=meta_cand.allocation_state,
                            status_reason=meta_cand.status_reason or carved_match.status_reason,
                            data_extents=meta_cand.data_extents,
                            resident_mft_offset=meta_cand.resident_mft_offset,
                            resident_sector_size=meta_cand.resident_sector_size,
                        )
                    )
                else:
                    merged_list.append(meta_cand)

        # Add remaining non-duplicate carved candidates
        for c in carved_candidates:
            if c.source_offset not in consumed_carved_offsets:
                merged_list.append(c)

        # Return sorted by source offset
        merged_list.sort(key=lambda x: x.source_offset)
        return merged_list
