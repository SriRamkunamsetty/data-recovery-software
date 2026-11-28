"""Streaming file carving engine over ReadOnlyBlockDevice."""

import concurrent.futures
import queue
import threading
import time
import uuid
from collections.abc import Callable

from recoverx.carving.registry import FileSignature, SignatureRegistry
from recoverx.carving.validators.base import ValidationResult
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.device import DeviceIdentity, StorageDevice
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.domain.scan import ScanProgress
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice


class _ThreadSafeDeviceProxy(ReadOnlyBlockDevice):
    """Mutex-guarded proxy allowing safe concurrent validation reads over readers."""

    def __init__(self, target: ReadOnlyBlockDevice) -> None:
        self._target = target
        self._lock = threading.Lock()

    @property
    def identity(self) -> DeviceIdentity:
        return self._target.identity

    @property
    def device_info(self) -> StorageDevice:
        return self._target.device_info

    @property
    def size_bytes(self) -> int:
        return self._target.size_bytes

    @property
    def logical_sector_size(self) -> int:
        return self._target.logical_sector_size

    @property
    def is_closed(self) -> bool:
        return self._target.is_closed

    def read_at(self, offset: int, length: int) -> bytes:
        with self._lock:
            return self._target.read_at(offset, length)

    def close(self) -> None:
        with self._lock:
            self._target.close()


class OperationCancelledError(Exception):
    """Raised when an active scan or recovery job is cancelled."""


class CancellationToken:
    """Thread-safe cancellation token for interruptible background operations."""

    def __init__(self) -> None:
        self._is_cancelled = threading.Event()

    def cancel(self) -> None:
        """Signal cancellation."""
        self._is_cancelled.set()

    @property
    def is_cancelled(self) -> bool:
        """True if cancellation was requested."""
        return self._is_cancelled.is_set()

    def check_cancelled(self) -> None:
        """Raise OperationCancelledError if cancellation was requested."""
        if self.is_cancelled:
            raise OperationCancelledError("Carving scan operation was cancelled.")


ProgressCallback = Callable[[ScanProgress], None]


class CarvingScanner:
    """Memory-safe, streaming file carver over ReadOnlyBlockDevice."""

    def __init__(
        self,
        registry: SignatureRegistry | None = None,
        chunk_size_bytes: int = 1024 * 1024,  # 1 MiB chunks
        overlap_bytes: int | None = None,
        progress_callback: ProgressCallback | None = None,
        workers: int = 1,
        readahead_chunks: int = 4,
        enable_fragment_reassembly: bool = False,
    ) -> None:
        if chunk_size_bytes <= 0:
            raise ValueError(f"chunk_size_bytes must be positive: {chunk_size_bytes}")

        effective_overlap = (
            overlap_bytes
            if overlap_bytes is not None
            else min(64 * 1024, max(4096, chunk_size_bytes // 4))
        )

        if effective_overlap < 0 or effective_overlap >= chunk_size_bytes:
            raise ValueError(
                f"overlap_bytes ({effective_overlap}) must be non-negative and smaller "
                f"than chunk_size_bytes ({chunk_size_bytes})"
            )

        self.registry = registry or SignatureRegistry.default_registry()
        self.chunk_size = chunk_size_bytes
        self.overlap = effective_overlap
        self.progress_callback = progress_callback
        self.workers = max(1, workers)
        self.readahead_chunks = max(1, readahead_chunks)
        self.enable_fragment_reassembly = enable_fragment_reassembly

    def scan(
        self,
        device: ReadOnlyBlockDevice,
        token: CancellationToken | None = None,
    ) -> list[RecoveryCandidate]:
        """Streamingly scan the device for file signatures and validate candidates.

        Memory remains strictly bounded by (readahead_chunks + 1) * (chunk_size + overlap).
        Gracefully continues on read errors.
        Stops within one chunk upon cancellation.
        """
        if self.workers > 1:
            candidates = self._scan_parallel(device, token=token)
        else:
            candidates = self._scan_sequential(device, token=token)

        if self.enable_fragment_reassembly and (token is None or not token.is_cancelled):
            from recoverx.carving.fragmented import BiFragmentReassembler

            reassembled = BiFragmentReassembler().reassemble_truncated(
                device, candidates, token=token
            )
            candidates.extend(reassembled)

        return candidates

    def _emit_progress(
        self,
        scanned: int,
        total_bytes: int,
        start_time: float,
        candidates_count: int,
        bad_sectors_count: int,
        sector_size: int,
    ) -> None:
        if self.progress_callback is None:
            return
        elapsed = time.perf_counter() - start_time
        current_sector = scanned // sector_size
        rem_seconds = (elapsed / scanned) * (total_bytes - scanned) if scanned > 0 else None
        prog = ScanProgress(
            phase="carving",
            bytes_scanned=scanned,
            total_bytes=total_bytes,
            elapsed_seconds=elapsed,
            candidates_found=candidates_count,
            bad_sectors_found=bad_sectors_count,
            current_sector=current_sector,
            estimated_remaining_seconds=rem_seconds,
        )
        self.progress_callback(prog)

    def _collect_chunk_hits(
        self,
        chunk: bytes,
        curr_offset: int,
        sector_size: int,
        token: CancellationToken | None,
    ) -> list[tuple[FileSignature, int, int]]:
        """Collect all aligned signature occurrences in the current primary chunk window."""
        hits: list[tuple[FileSignature, int, int]] = []
        scan_limit = min(self.chunk_size, len(chunk))
        for sig in self.registry.signatures:
            if token is not None and token.is_cancelled:
                break
            pos = 0
            while pos < scan_limit:
                idx = chunk.find(sig.magic, pos)
                if idx == -1 or idx >= scan_limit:
                    break
                abs_offset = curr_offset + idx
                cand_offset = abs_offset - sig.magic_offset
                if cand_offset < 0 or (sig.sector_aligned and cand_offset % sector_size != 0):
                    pos = idx + 1
                    continue
                hits.append((sig, abs_offset, cand_offset))
                pos = idx + max(1, len(sig.magic))
        return hits

    def _record_validated_candidate(
        self,
        sig: FileSignature,
        abs_offset: int,
        cand_offset: int,
        result: ValidationResult,
        candidates: list[RecoveryCandidate],
        found_offsets: set[int],
        skipped_ranges: list[tuple[int, int]],
    ) -> None:
        found_offsets.add(cand_offset)
        candidate_id = f"cand-{uuid.uuid4().hex[:8]}"
        filename = f"carved_0x{cand_offset:08X}.{result.extension}"
        rel_path = f"Carved/{result.extension.upper()}/{filename}"
        candidates.append(
            RecoveryCandidate(
                candidate_id=candidate_id,
                filename=filename,
                relative_path=rel_path,
                extension=result.extension,
                size_bytes=result.size_bytes,
                source_offset=cand_offset,
                source_method=RecoverySourceMethod.CARVED,
                status=result.status,
                sha256_hash=result.sha256,
                notes=result.notes,
            )
        )
        if result.status == CandidateStatus.STRUCTURE_VALIDATED and result.size_bytes > 0:
            skipped_ranges.append((abs_offset, abs_offset + result.size_bytes))
        for start_rel, end_rel in result.inner_ranges_to_skip:
            skipped_ranges.append((abs_offset + start_rel, abs_offset + end_rel))

    def _scan_sequential(
        self,
        device: ReadOnlyBlockDevice,
        token: CancellationToken | None = None,
    ) -> list[RecoveryCandidate]:
        candidates: list[RecoveryCandidate] = []
        found_offsets: set[int] = set()
        skipped_ranges: list[tuple[int, int]] = []
        bad_sectors_count = 0
        start_time = time.perf_counter()

        total_bytes = device.size_bytes
        curr_offset = 0
        sector_size = max(1, device.logical_sector_size)

        while curr_offset < total_bytes:
            if token is not None and token.is_cancelled:
                break

            remaining_bytes = total_bytes - curr_offset
            read_len = min(self.chunk_size + self.overlap, remaining_bytes)

            try:
                chunk = device.read_at(curr_offset, read_len)
            except DeviceReadError:
                bad_sectors_count += 1
                curr_offset += sector_size
                continue

            if not chunk:
                break

            for sig, abs_offset, cand_offset in self._collect_chunk_hits(
                chunk, curr_offset, sector_size, token
            ):
                if token is not None and token.is_cancelled:
                    break
                if cand_offset in found_offsets or self._is_in_skipped_ranges(
                    cand_offset, skipped_ranges
                ):
                    continue
                result = sig.validator.validate(device, cand_offset)
                self._record_validated_candidate(
                    sig,
                    abs_offset,
                    cand_offset,
                    result,
                    candidates,
                    found_offsets,
                    skipped_ranges,
                )

            curr_offset += self.chunk_size
            self._emit_progress(
                min(curr_offset, total_bytes),
                total_bytes,
                start_time,
                len(candidates),
                bad_sectors_count,
                sector_size,
            )

        return candidates

    def _scan_parallel(
        self,
        device: ReadOnlyBlockDevice,
        token: CancellationToken | None = None,
    ) -> list[RecoveryCandidate]:
        """Bounded read-ahead producer + parallel validation pool matching sequential outputs."""
        candidates: list[RecoveryCandidate] = []
        found_offsets: set[int] = set()
        skipped_ranges: list[tuple[int, int]] = []
        bad_sectors_count = 0
        start_time = time.perf_counter()

        total_bytes = device.size_bytes
        sector_size = max(1, device.logical_sector_size)
        safe_device = _ThreadSafeDeviceProxy(device)
        chunk_queue: queue.Queue[tuple[int, bytes, int] | None] = queue.Queue(
            maxsize=self.readahead_chunks
        )
        stop_producer = threading.Event()

        def producer() -> None:
            off = 0
            local_bad = 0
            while off < total_bytes and not stop_producer.is_set():
                if token is not None and token.is_cancelled:
                    break
                rem = total_bytes - off
                read_len = min(self.chunk_size + self.overlap, rem)
                try:
                    data = safe_device.read_at(off, read_len)
                except DeviceReadError:
                    local_bad += 1
                    off += sector_size
                    continue
                if not data:
                    break
                while not stop_producer.is_set():
                    if token is not None and token.is_cancelled:
                        break
                    try:
                        chunk_queue.put((off, data, local_bad), timeout=0.05)
                        local_bad = 0
                        break
                    except queue.Full:
                        continue
                off += self.chunk_size
            chunk_queue.put(None)

        prod_thread = threading.Thread(target=producer, name="carve-readahead", daemon=True)
        prod_thread.start()

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=self.workers) as pool:
                while True:
                    if token is not None and token.is_cancelled:
                        stop_producer.set()
                        break
                    item = chunk_queue.get()
                    if item is None:
                        break
                    curr_offset, chunk, bad_delta = item
                    bad_sectors_count += bad_delta

                    raw_hits = self._collect_chunk_hits(chunk, curr_offset, sector_size, token)
                    # Filter already-known offsets prior to submitting batch
                    pending_hits = [
                        (sig, abs_off, cand_off)
                        for sig, abs_off, cand_off in raw_hits
                        if cand_off not in found_offsets
                        and not self._is_in_skipped_ranges(cand_off, skipped_ranges)
                    ]
                    if pending_hits:
                        futures = [
                            (
                                sig,
                                abs_off,
                                cand_off,
                                pool.submit(sig.validator.validate, safe_device, cand_off),
                            )
                            for sig, abs_off, cand_off in pending_hits
                        ]
                        for sig, abs_off, cand_off, fut in futures:
                            if token is not None and token.is_cancelled:
                                stop_producer.set()
                                break
                            # Re-check deterministic skip ranges in original scan order
                            if cand_off in found_offsets or self._is_in_skipped_ranges(
                                cand_off, skipped_ranges
                            ):
                                continue
                            result = fut.result()
                            self._record_validated_candidate(
                                sig,
                                abs_off,
                                cand_off,
                                result,
                                candidates,
                                found_offsets,
                                skipped_ranges,
                            )

                    scanned = min(curr_offset + self.chunk_size, total_bytes)
                    self._emit_progress(
                        scanned,
                        total_bytes,
                        start_time,
                        len(candidates),
                        bad_sectors_count,
                        sector_size,
                    )
        finally:
            stop_producer.set()
            # Drain queue briefly so producer cannot block on put()
            while True:
                try:
                    if chunk_queue.get_nowait() is None:
                        break
                except queue.Empty:
                    break
            prod_thread.join(timeout=2.0)

        return candidates

    def _is_in_skipped_ranges(self, offset: int, ranges: list[tuple[int, int]]) -> bool:
        """Check if offset falls inside an inner embedded sub-object range."""
        return any(start <= offset < end for start, end in ranges)
