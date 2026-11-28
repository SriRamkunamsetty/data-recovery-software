"""Conservative bi-fragment gap carving and reassembly for JPEG and MP4/MOV (M28)."""

from __future__ import annotations

import hashlib
import struct
import uuid
from typing import TYPE_CHECKING

from recoverx.carving.validators.isobmff import IsoBmffValidator
from recoverx.carving.validators.jpeg import JpegValidator
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.device import DeviceIdentity, StorageDevice
from recoverx.domain.enums import CandidateStatus, DeviceTriageStatus, RecoverySourceMethod
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice

if TYPE_CHECKING:
    from recoverx.carving.scanner import CancellationToken


class SegmentedBlockDevice(ReadOnlyBlockDevice):
    """Virtual ReadOnlyBlockDevice stitching arbitrary non-contiguous device extents."""

    def __init__(
        self,
        backing: ReadOnlyBlockDevice,
        extents: tuple[tuple[int, int], ...],
    ) -> None:
        self._backing = backing
        self._extents = extents
        self._total = sum(length for _, length in extents)
        self._closed = False
        ident = DeviceIdentity(
            vendor=backing.identity.vendor,
            product=backing.identity.product,
            serial=backing.identity.serial,
            capacity_bytes=self._total,
            logical_sector_size=backing.logical_sector_size,
            physical_sector_size=backing.identity.physical_sector_size,
            disk_identifier=backing.identity.disk_identifier,
            sector0_hash="",
        )
        self._info = StorageDevice(
            identity=ident,
            bus_type=backing.device_info.bus_type,
            physical_disk_number=backing.device_info.physical_disk_number,
            drive_letters=backing.device_info.drive_letters,
            is_removable=backing.device_info.is_removable,
            is_read_only=True,
            triage_status=DeviceTriageStatus.UNKNOWN,
        )

    @property
    def identity(self) -> DeviceIdentity:
        return self._info.identity

    @property
    def device_info(self) -> StorageDevice:
        return self._info

    @property
    def size_bytes(self) -> int:
        return self._total

    @property
    def logical_sector_size(self) -> int:
        return self._backing.logical_sector_size

    @property
    def is_closed(self) -> bool:
        return self._closed or self._backing.is_closed

    def read_at(self, offset: int, length: int) -> bytes:
        self.validate_bounds(offset, length)
        if length == 0:
            return b""
        chunks: list[bytes] = []
        remaining = length
        pos = offset
        ext_base = 0
        for ext_off, ext_len in self._extents:
            ext_end = ext_base + ext_len
            if ext_base <= pos < ext_end:
                in_ext = pos - ext_base
                take = min(remaining, ext_end - pos)
                data = self._backing.read_at(ext_off + in_ext, take)
                chunks.append(data)
                pos += len(data)
                remaining -= len(data)
                if len(data) < take or remaining == 0:
                    break
            ext_base = ext_end
        return b"".join(chunks)

    def close(self) -> None:
        self._closed = True


class BiFragmentReassembler:
    """Experimental bi-fragment carving for fragmented JPEG and MP4/MOV files."""

    def __init__(
        self,
        cluster_step_bytes: int = 4096,
        max_gap_bytes: int = 2 * 1024 * 1024,
        max_tail_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        self.cluster_step_bytes = max(512, cluster_step_bytes)
        self.max_gap_bytes = max_gap_bytes
        self.max_tail_bytes = max_tail_bytes
        self._jpeg = JpegValidator()
        self._mp4 = IsoBmffValidator("MP4")

    def reassemble_truncated(
        self,
        device: ReadOnlyBlockDevice,
        candidates: list[RecoveryCandidate],
        token: CancellationToken | None = None,
    ) -> list[RecoveryCandidate]:
        """Try bridging a single intervening gap for truncated JPEG/MP4/MOV candidates."""
        extras: list[RecoveryCandidate] = []
        for cand in candidates:
            if token is not None and token.is_cancelled:
                break
            if cand.status != CandidateStatus.TRUNCATED:
                continue
            if cand.extension == "jpg":
                bridge = self._try_bridge_jpeg(device, cand, token=token)
                if bridge is not None:
                    extras.append(bridge)
            elif cand.extension in ("mp4", "mov"):
                bridge = self._try_bridge_isobmff(device, cand, token=token)
                if bridge is not None:
                    extras.append(bridge)
        return extras

    def _hash_extents(
        self,
        device: ReadOnlyBlockDevice,
        extents: tuple[tuple[int, int], ...],
        limit_bytes: int,
    ) -> str | None:
        h = hashlib.sha256()
        rem = limit_bytes
        try:
            for ext_off, ext_len in extents:
                if rem <= 0:
                    break
                take = min(rem, ext_len)
                pos = 0
                while pos < take:
                    step = min(64 * 1024, take - pos)
                    buf = device.read_at(ext_off + pos, step)
                    if not buf:
                        return None
                    h.update(buf)
                    pos += len(buf)
                    rem -= len(buf)
        except DeviceReadError:
            return None
        return h.hexdigest()

    def _try_bridge_jpeg(
        self,
        device: ReadOnlyBlockDevice,
        cand: RecoveryCandidate,
        token: CancellationToken | None = None,
    ) -> RecoveryCandidate | None:
        start = cand.source_offset
        if cand.size_bytes <= 0 or start + cand.size_bytes >= device.size_bytes:
            return None
        # Probe first fragment aligned prefix around where truncation stopped
        step = self.cluster_step_bytes
        max_prefix = min(cand.size_bytes, device.size_bytes - start)
        top_aligned = (max_prefix // step) * step
        candidates_prefix = [max_prefix]
        for k in range(4):
            val_p = top_aligned - k * step
            if val_p >= step:
                candidates_prefix.append(val_p)
        aligned_prefixes = sorted(set(candidates_prefix), reverse=True)
        for prefix_len in aligned_prefixes:
            if token is not None and token.is_cancelled:
                return None
            if prefix_len <= 0:
                continue
            gap_base = start + prefix_len
            first_cluster = ((gap_base + step - 1) // step) * step
            if first_cluster == gap_base:
                first_cluster += step
            end_search = min(device.size_bytes - 2, gap_base + self.max_gap_bytes)
            for frag2_off in range(first_cluster, end_search, step):
                if token is not None and token.is_cancelled:
                    return None
                delta = frag2_off - gap_base
                frag2_len = min(self.max_tail_bytes, device.size_bytes - frag2_off)
                if frag2_len <= 2:
                    break
                try:
                    probe = device.read_at(frag2_off, min(frag2_len, 65536))
                except DeviceReadError:
                    continue
                if b"\xff\xd9" not in probe and frag2_len <= 65536:
                    continue
                if not any(probe[: min(len(probe), self.cluster_step_bytes)]):
                    continue
                # Quick skip unless frag2 looks like JPEG continuation (no fresh SOI header)
                if probe.startswith(b"\xff\xd8"):
                    continue
                extents = ((start, prefix_len), (frag2_off, frag2_len))
                virt = SegmentedBlockDevice(device, extents)
                val = self._jpeg.validate(virt, 0, max_search_bytes=virt.size_bytes)
                if (
                    val.status == CandidateStatus.STRUCTURE_VALIDATED
                    and val.size_bytes > prefix_len
                ):
                    frag2_used = val.size_bytes - prefix_len
                    final_extents = ((start, prefix_len), (frag2_off, frag2_used))
                    sha = self._hash_extents(device, final_extents, val.size_bytes)
                    return RecoveryCandidate(
                        candidate_id=f"reasm-{uuid.uuid4().hex[:8]}",
                        filename=f"reassembled_0x{start:08X}.jpg",
                        relative_path=f"Carved/Reassembled/reassembled_0x{start:08X}.jpg",
                        extension="jpg",
                        size_bytes=val.size_bytes,
                        source_offset=start,
                        source_method=RecoverySourceMethod.REASSEMBLED,
                        status=CandidateStatus.STRUCTURE_VALIDATED,
                        sha256_hash=sha,
                        notes=(
                            f"Bi-fragment JPEG reassembled across {delta} B gap "
                            "(experimental gap carving)"
                        ),
                        data_extents=final_extents,
                    )
        return None

    def _try_bridge_isobmff(
        self,
        device: ReadOnlyBlockDevice,
        cand: RecoveryCandidate,
        token: CancellationToken | None = None,
    ) -> RecoveryCandidate | None:
        start = cand.source_offset
        step = self.cluster_step_bytes
        if start + 16 >= device.size_bytes:
            return None
        # Compute clean contiguous box boundary length before corruption/gap
        try:
            pos = start
            prefix_len = 0
            limit = min(device.size_bytes, start + max(cand.size_bytes, 65536))
            while pos + 8 <= limit:
                hdr = device.read_at(pos, 8)
                bsz = struct.unpack(">I", hdr[:4])[0]
                btype = hdr[4:8]
                if bsz < 8 or not all(32 <= b <= 126 for b in btype) or pos + bsz > limit:
                    break
                prefix_len += bsz
                pos += bsz
        except DeviceReadError:
            return None

        if prefix_len <= 0:
            return None

        gap_base = start + prefix_len
        first_cluster = ((gap_base + step - 1) // step) * step
        if first_cluster == gap_base:
            first_cluster += step
        end_search = min(device.size_bytes - 8, gap_base + self.max_gap_bytes)
        for frag2_off in range(first_cluster, end_search, step):
            if token is not None and token.is_cancelled:
                return None
            delta = frag2_off - gap_base
            try:
                hdr2 = device.read_at(frag2_off, 8)
            except DeviceReadError:
                continue
            box_type2 = hdr2[4:8]
            if box_type2 not in (b"moov", b"mdat", b"free", b"meta"):
                continue
            frag2_len = min(self.max_tail_bytes, device.size_bytes - frag2_off)
            extents = ((start, prefix_len), (frag2_off, frag2_len))
            virt = SegmentedBlockDevice(device, extents)
            val = self._mp4.validate(virt, 0, max_search_bytes=virt.size_bytes)
            if val.status == CandidateStatus.STRUCTURE_VALIDATED and val.size_bytes > prefix_len:
                frag2_used = val.size_bytes - prefix_len
                final_extents = ((start, prefix_len), (frag2_off, frag2_used))
                sha = self._hash_extents(device, final_extents, val.size_bytes)
                ext = cand.extension or val.extension
                return RecoveryCandidate(
                    candidate_id=f"reasm-{uuid.uuid4().hex[:8]}",
                    filename=f"reassembled_0x{start:08X}.{ext}",
                    relative_path=f"Carved/Reassembled/reassembled_0x{start:08X}.{ext}",
                    extension=ext,
                    size_bytes=val.size_bytes,
                    source_offset=start,
                    source_method=RecoverySourceMethod.REASSEMBLED,
                    status=CandidateStatus.STRUCTURE_VALIDATED,
                    sha256_hash=sha,
                    notes=(
                        f"Bi-fragment {ext.upper()} reassembled across {delta} B gap "
                        "(experimental gap carving)"
                    ),
                    data_extents=final_extents,
                )
        return None
