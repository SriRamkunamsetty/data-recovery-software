"""Unit and regression tests for M27 parallel pipeline and M28 bi-fragment gap carving."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

from recoverx.carving.fragmented import BiFragmentReassembler, SegmentedBlockDevice
from recoverx.carving.scanner import CancellationToken, CarvingScanner
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.services.recovery_service import RecoveryService
from tests.fixtures.sample_files import create_minimal_jpeg


def _make_minimal_mp4_boxes() -> tuple[bytes, bytes]:
    """Return (ftyp+mdat prefix, moov suffix) forming a valid multi-box MP4."""
    ftyp = struct.pack(">I4s4sI", 20, b"ftyp", b"isom", 512) + b"isom"
    mdat = struct.pack(">I4s", 32, b"mdat") + (b"\xaa" * 24)
    # Build minimal valid moov container
    mvhd_payload = b"\x00" * 24
    mvhd = struct.pack(">I4s", 8 + len(mvhd_payload), b"mvhd") + mvhd_payload
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    return ftyp + mdat, moov


def test_parallel_carving_matches_single_threaded_and_cancels(tmp_path: Path) -> None:
    """M27: Parallel read-ahead scan matches sequential results identically and cancels cleanly."""
    img = bytearray(3 * 1024 * 1024)
    jpg = create_minimal_jpeg()
    ftyp_mdat, moov = _make_minimal_mp4_boxes()
    mp4 = ftyp_mdat + moov

    img[64 * 1024 : 64 * 1024 + len(jpg)] = jpg
    img[1024 * 1024 : 1024 * 1024 + len(mp4)] = mp4
    img[2 * 1024 * 1024 : 2 * 1024 * 1024 + len(jpg)] = jpg

    img_path = tmp_path / "parallel.img"
    img_path.write_bytes(bytes(img))

    with DiskImageReader(img_path) as dev:
        c1 = CarvingScanner(chunk_size_bytes=512 * 1024, workers=1).scan(dev)
        c4 = CarvingScanner(chunk_size_bytes=512 * 1024, workers=4, readahead_chunks=3).scan(dev)

    sig1 = [(c.source_offset, c.extension, c.size_bytes, c.status, c.sha256_hash) for c in c1]
    sig4 = [(c.source_offset, c.extension, c.size_bytes, c.status, c.sha256_hash) for c in c4]
    assert sig4 == sig1
    assert len(sig4) >= 3

    # Verify cancellation within 1 chunk
    tok = CancellationToken()
    chunks_seen = 0

    def on_progress(_p: object) -> None:
        nonlocal chunks_seen
        chunks_seen += 1
        tok.cancel()

    with DiskImageReader(img_path) as dev:
        CarvingScanner(
            chunk_size_bytes=512 * 1024,
            workers=4,
            readahead_chunks=2,
            progress_callback=on_progress,
        ).scan(dev, token=tok)
    assert chunks_seen <= 2


def test_bi_fragment_jpeg_and_mp4_reassembly_and_recovery(tmp_path: Path) -> None:
    """M28: Fragmented JPEG & MP4 across non-contiguous gaps reassemble and recover bit-perfect."""
    base_jpg = create_minimal_jpeg()
    # Build a cluster-spanning JPEG (>4096 bytes) so frag1 fills 1 cluster cleanly
    eoi_pos = base_jpg.rfind(b"\xff\xd9")
    jpg = base_jpg[:eoi_pos] + (b"\x12\x34" * 2100) + b"\xff\xd9"
    cluster = 4096
    jpg_frag1 = jpg[:cluster]
    jpg_frag2 = jpg[cluster:]

    mp4_head, mp4_moov = _make_minimal_mp4_boxes()
    full_mp4 = mp4_head + mp4_moov

    img = bytearray(512 * 1024)
    # Place JPG frag 1 at 16 KiB, intervening unrelated cluster with invalid marker at 20 KiB,
    # and JPG frag 2 at 32 KiB
    img[16 * 1024 : 16 * 1024 + len(jpg_frag1)] = jpg_frag1
    img[20 * 1024 : 32 * 1024] = b"\xff\xab" * (6 * 1024)
    img[32 * 1024 : 32 * 1024 + len(jpg_frag2)] = jpg_frag2

    # Place MP4 head at 128 KiB, garbage at 132..140 KiB, moov at 144 KiB
    img[128 * 1024 : 128 * 1024 + len(mp4_head)] = mp4_head
    img[132 * 1024 : 140 * 1024] = b"\x55" * (8 * 1024)
    img[144 * 1024 : 144 * 1024 + len(mp4_moov)] = mp4_moov

    img_path = tmp_path / "fragmented.img"
    img_path.write_bytes(bytes(img))
    out_dir = tmp_path / "recovered"

    with DiskImageReader(img_path) as dev:
        scanner = CarvingScanner(enable_fragment_reassembly=False)
        initial = scanner.scan(dev)
        reasm = BiFragmentReassembler(cluster_step_bytes=cluster).reassemble_truncated(dev, initial)

        jpg_cands = [
            c
            for c in reasm
            if c.extension == "jpg" and c.source_method == RecoverySourceMethod.REASSEMBLED
        ]
        mp4_cands = [
            c
            for c in reasm
            if c.extension == "mp4" and c.source_method == RecoverySourceMethod.REASSEMBLED
        ]
        assert len(jpg_cands) == 1
        assert jpg_cands[0].status == CandidateStatus.STRUCTURE_VALIDATED
        assert jpg_cands[0].sha256_hash == hashlib.sha256(jpg).hexdigest()

        assert len(mp4_cands) == 1
        assert mp4_cands[0].status == CandidateStatus.STRUCTURE_VALIDATED
        assert mp4_cands[0].sha256_hash == hashlib.sha256(full_mp4).hexdigest()

        # Full extraction through RecoveryService verifies exact bytes on disk
        rec = RecoveryService(resolver=FakeVolumeIdentityResolver())
        results = rec.recover_candidates(dev, out_dir, [jpg_cands[0], mp4_cands[0]])
        assert all(r.is_successful for r in results)
        assert Path(results[0].destination_path).read_bytes() == jpg
        assert Path(results[1].destination_path).read_bytes() == full_mp4


def test_segmented_block_device_reads_across_boundaries(tmp_path: Path) -> None:
    """SegmentedBlockDevice stitches multiple extents seamlessly."""
    p = tmp_path / "seg.bin"
    p.write_bytes(b"AAAA----BBBB----CCCC")
    with DiskImageReader(p) as raw:
        virt = SegmentedBlockDevice(raw, ((0, 4), (8, 4), (16, 4)))
        assert virt.size_bytes == 12
        assert virt.read_at(0, 12) == b"AAAABBBBCCCC"
        assert virt.read_at(2, 8) == b"AABBBBCC"


def test_scanner_parallel_with_fragment_reassembly_and_cancellation(tmp_path: Path) -> None:
    """CarvingScanner(workers=2, enable_fragment_reassembly=True) reassembles and honors cancel."""
    base_jpg = create_minimal_jpeg()
    eoi_pos = base_jpg.rfind(b"\xff\xd9")
    jpg = base_jpg[:eoi_pos] + (b"\x12\x34" * 2100) + b"\xff\xd9"
    cluster = 4096
    jpg_frag1 = jpg[:cluster]
    jpg_frag2 = jpg[cluster:]

    mp4_head, mp4_moov = _make_minimal_mp4_boxes()
    full_mp4 = mp4_head + mp4_moov

    img = bytearray(256 * 1024)
    img[16 * 1024 : 16 * 1024 + len(jpg_frag1)] = jpg_frag1
    img[20 * 1024 : 32 * 1024] = b"\xff\xab" * (6 * 1024)
    img[32 * 1024 : 32 * 1024 + len(jpg_frag2)] = jpg_frag2

    img[128 * 1024 : 128 * 1024 + len(mp4_head)] = mp4_head
    img[132 * 1024 : 140 * 1024] = b"\x55" * (8 * 1024)
    img[144 * 1024 : 144 * 1024 + len(mp4_moov)] = mp4_moov

    img_path = tmp_path / "parallel_frag.img"
    img_path.write_bytes(bytes(img))

    with DiskImageReader(img_path) as dev:
        all_cands = CarvingScanner(
            chunk_size_bytes=64 * 1024,
            workers=2,
            enable_fragment_reassembly=True,
        ).scan(dev)

        reasm_jpg = [
            c
            for c in all_cands
            if c.extension == "jpg" and c.source_method == RecoverySourceMethod.REASSEMBLED
        ]
        reasm_mp4 = [
            c
            for c in all_cands
            if c.extension == "mp4" and c.source_method == RecoverySourceMethod.REASSEMBLED
        ]
        assert len(reasm_jpg) == 1
        assert reasm_jpg[0].sha256_hash == hashlib.sha256(jpg).hexdigest()
        assert len(reasm_mp4) == 1
        assert reasm_mp4[0].sha256_hash == hashlib.sha256(full_mp4).hexdigest()

        # Verify BiFragmentReassembler cancellation aborts immediately
        initial = CarvingScanner(workers=2, enable_fragment_reassembly=False).scan(dev)
        tok = CancellationToken()
        tok.cancel()
        cancelled_reasm = BiFragmentReassembler(cluster_step_bytes=cluster).reassemble_truncated(
            dev, initial, token=tok
        )
        assert cancelled_reasm == []
