"""Unit and integration tests for NTFS metadata recovery engine."""

import ctypes
import hashlib
import os
import struct
import sys
from pathlib import Path

import pytest

from recoverx.domain.enums import AllocationState, CandidateStatus, FileSystemType
from recoverx.filesystems.ntfs.lznt1 import Lznt1DecompressionError, decompress_lznt1
from recoverx.filesystems.ntfs.mft_record import MftRecord
from recoverx.filesystems.ntfs.parser import NtfsFileSystem
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.services.candidate_reader import read_candidate_preview_bytes
from recoverx.services.destination_writer import RecoveryDestinationWriter
from tests.fixtures.ntfs_builder import SyntheticNtfsBuilder
from tests.fixtures.sample_files import create_minimal_jpeg, create_minimal_png
from tests.integration.test_ntfs_end_to_end import (
    _encode_ntfs_mft_record,
    _make_filename_attr,
    _make_nonresident_data_attr,
    _make_resident_data_attr,
)


def test_ntfs_deleted_files_recovery(tmp_path: Path) -> None:
    """Verify deleted files in NTFS recover with exact names, paths, and matching hashes."""
    builder = SyntheticNtfsBuilder(volume_label="REC_NTFS")

    jpeg_bytes = create_minimal_jpeg()
    # Large PNG exceeding resident limit (e.g. 5000 bytes)
    png_bytes = create_minimal_png() + b"\x00" * 4096

    # 1. Directory: "Reports" (parent 5)
    dir_idx = builder.add_file(
        "Reports",
        content=b"",
        is_directory=True,
        parent_record_index=5,
    )

    # 2. Deleted resident JPEG file in Root (parent 5)
    builder.add_file(
        "Photo_Small.jpg",
        jpeg_bytes,
        is_deleted=True,
        is_resident=True,
        parent_record_index=5,
    )

    # 3. Deleted non-resident PNG file in Root (parent 5)
    builder.add_file(
        "Chart_Large.png",
        png_bytes,
        is_deleted=True,
        is_resident=False,
        parent_record_index=5,
    )

    # 4. Deleted file in subdirectory "Reports"
    report_text = b"Quarterly forensic recovery report summary text."
    builder.add_file(
        "Summary.txt",
        report_text,
        is_deleted=True,
        is_resident=True,
        parent_record_index=dir_idx,
        relative_dir="Reports",
    )

    # 5. Overwritten deleted file (marked in use in $Bitmap)
    builder.add_file(
        "Overwritten.bin",
        b"Cluster data reallocated by new file",
        is_deleted=True,
        is_resident=False,
        is_overwritten=True,
        parent_record_index=5,
    )

    # 6. Active file (excluded from deleted scan)
    builder.add_file(
        "Active_Doc.txt",
        b"Active live document content",
        is_deleted=False,
        parent_record_index=5,
    )

    # 7. Corrupted MFT record (fixup error)
    builder.add_file(
        "Corrupted.dat",
        b"Broken fixup bytes",
        is_deleted=True,
        corrupt_fixup=True,
        parent_record_index=5,
    )

    manifest = builder.build(tmp_path / "ntfs_recovery.img")

    fs = NtfsFileSystem()
    with DiskImageReader(manifest.image_path) as reader:
        assert fs.detect(reader)
        info = fs.get_fs_info(reader)
        assert info is not None
        assert info.fs_type == FileSystemType.NTFS
        assert info.volume_label == "REC_NTFS"

        # Recover deleted candidates only (include_active=False)
        candidates = fs.recover_candidates(reader, base_offset=0, include_active=False)

        cand_by_name = {c.filename: c for c in candidates}

        # 1. Check Photo_Small.jpg (resident deleted JPEG)
        assert "Photo_Small.jpg" in cand_by_name
        jpg_cand = cand_by_name["Photo_Small.jpg"]
        assert jpg_cand.status == CandidateStatus.STRUCTURE_VALIDATED
        assert jpg_cand.size_bytes == len(jpeg_bytes)
        assert jpg_cand.sha256_hash == hashlib.sha256(jpeg_bytes).hexdigest()

        # 2. Check Chart_Large.png (non-resident deleted PNG)
        assert "Chart_Large.png" in cand_by_name
        png_cand = cand_by_name["Chart_Large.png"]
        assert png_cand.status == CandidateStatus.STRUCTURE_VALIDATED
        assert png_cand.size_bytes == len(png_bytes)
        assert png_cand.sha256_hash == hashlib.sha256(png_bytes).hexdigest()

        # 3. Check Summary.txt in Reports subdirectory
        assert "Summary.txt" in cand_by_name
        txt_cand = cand_by_name["Summary.txt"]
        assert txt_cand.status == CandidateStatus.METADATA_RECOVERED
        assert txt_cand.relative_path == "Reports/Summary.txt"
        assert txt_cand.size_bytes == len(report_text)
        assert txt_cand.sha256_hash == hashlib.sha256(report_text).hexdigest()

        # 4. Check Overwritten.bin (detected in $Bitmap as reallocated)
        assert "Overwritten.bin" in cand_by_name
        over_cand = cand_by_name["Overwritten.bin"]
        assert over_cand.status == CandidateStatus.UNVERIFIED
        assert over_cand.allocation_state == AllocationState.OVERWRITTEN

        # 5. Active file is NOT included
        assert "Active_Doc.txt" not in cand_by_name


def test_ntfs_include_active_files_recovery(tmp_path: Path) -> None:
    """Verify include_active=True recovers both active and deleted files."""
    builder = SyntheticNtfsBuilder()
    builder.add_file("Active.txt", b"Hello active file", is_deleted=False)
    builder.add_file("Deleted.txt", b"Hello deleted file", is_deleted=True)
    manifest = builder.build(tmp_path / "ntfs_active.img")

    fs = NtfsFileSystem()
    with DiskImageReader(manifest.image_path) as reader:
        candidates = fs.recover_candidates(reader, base_offset=0, include_active=True)
        cand_by_name = {c.filename: c for c in candidates}

        assert "Active.txt" in cand_by_name
        assert cand_by_name["Active.txt"].status == CandidateStatus.METADATA_RECOVERED
        assert cand_by_name["Active.txt"].allocation_state == AllocationState.ALLOCATED

        assert "Deleted.txt" in cand_by_name
        assert cand_by_name["Deleted.txt"].status in (
            CandidateStatus.METADATA_RECOVERED,
            CandidateStatus.STRUCTURE_VALIDATED,
        )


def _compress_lznt1_chunk(chunk: bytes) -> bytes:
    """Encode a <= 4096-byte block as a valid [MS-XCA] LZNT1 compressed or raw chunk."""
    assert 0 < len(chunk) <= 4096
    payload = bytearray()
    pos = 0
    n = len(chunk)

    while pos < n:
        tag_idx = len(payload)
        payload.append(0)
        tag = 0
        for bit in range(8):
            if pos >= n:
                break
            disp_bits = max(4, (pos - 1).bit_length()) if pos > 0 else 4
            len_bits = 16 - disp_bits
            max_len = min((1 << len_bits) + 2, n - pos)
            max_disp = min(1 << disp_bits, pos)

            best_len = 0
            best_disp = 0
            if pos > 0 and max_len >= 3:
                for disp in range(1, max_disp + 1):
                    src = pos - disp
                    match_len = 0
                    while match_len < max_len and chunk[src + match_len] == chunk[pos + match_len]:
                        match_len += 1
                    if match_len > best_len:
                        best_len = match_len
                        best_disp = disp
                        if best_len == max_len:
                            break

            if best_len >= 3:
                tag |= 1 << bit
                token = ((best_disp - 1) << len_bits) | (best_len - 3)
                payload.extend(token.to_bytes(2, "little"))
                pos += best_len
            else:
                payload.append(chunk[pos])
                pos += 1
        payload[tag_idx] = tag

    if len(payload) >= n:
        hdr = 0x3000 | (n - 1)
        return hdr.to_bytes(2, "little") + chunk

    hdr = 0xB000 | (len(payload) - 1)
    return hdr.to_bytes(2, "little") + bytes(payload)


def _compress_lznt1(data: bytes, add_terminator: bool = True) -> bytes:
    """Encode arbitrary bytes into a multi-chunk [MS-XCA] LZNT1 stream."""
    out = bytearray()
    for off in range(0, len(data), 4096):
        out.extend(_compress_lznt1_chunk(data[off : off + 4096]))
    if add_terminator:
        out.extend(b"\x00\x00")
    return bytes(out)


def _make_compressed_nonresident_attr(
    runs: list[tuple[int, int]],
    real_size: int,
    initialized_size: int | None = None,
    compression_unit: int = 4,
    flags: int = 0x0001,
) -> bytes:
    """Build a non-resident $DATA (0x80) attribute supporting sparse runs (lcn < 0)."""
    runlist = bytearray()
    prev_lcn = 0
    for lcn, count in runs:
        len_bytes = count.to_bytes(2, "little").rstrip(b"\x00") or b"\x00"
        if lcn < 0:
            # Sparse run: off_size == 0
            runlist.append(len(len_bytes))
            runlist.extend(len_bytes)
        else:
            delta = lcn - prev_lcn
            prev_lcn = lcn
            off_bytes = delta.to_bytes(4, "little", signed=True)
            while len(off_bytes) > 1 and (
                (off_bytes[-1] == 0x00 and (off_bytes[-2] & 0x80) == 0)
                or (off_bytes[-1] == 0xFF and (off_bytes[-2] & 0x80) != 0)
            ):
                off_bytes = off_bytes[:-1]
            runlist.append((len(off_bytes) << 4) | len(len_bytes))
            runlist.extend(len_bytes)
            runlist.extend(off_bytes)
    runlist.append(0x00)

    run_off = 72 if compression_unit > 0 else 64
    total_len = (run_off + len(runlist) + 7) & ~7
    attr = bytearray(total_len)
    struct.pack_into("<II", attr, 0, 0x80, total_len)
    attr[8] = 1
    struct.pack_into("<H", attr, 12, flags)
    struct.pack_into("<H", attr, 32, run_off)
    struct.pack_into("<H", attr, 34, compression_unit)
    eff_init = real_size if initialized_size is None else initialized_size
    total_clusters = sum(c for _, c in runs)
    struct.pack_into("<QQ", attr, 16, 0, max(0, total_clusters - 1))
    struct.pack_into("<QQQ", attr, 40, total_clusters * 512, real_size, eff_init)
    attr[run_off : run_off + len(runlist)] = runlist
    return bytes(attr)


def _make_efs_logged_utility_attr() -> bytes:
    """Build a minimal resident $EFS (0x100) logged utility stream attribute."""
    name_utf16 = "$EFS".encode("utf-16-le")
    name_off = 24
    val_off = 32
    payload = b"\x01\x00\x00\x00" * 4
    total_len = (val_off + len(payload) + 7) & ~7
    attr = bytearray(total_len)
    struct.pack_into("<II", attr, 0, 0x100, total_len)
    attr[8] = 0
    attr[9] = len("$EFS")
    struct.pack_into("<H", attr, 10, name_off)
    struct.pack_into("<IH", attr, 16, len(payload), val_off)
    attr[name_off : name_off + len(name_utf16)] = name_utf16
    attr[val_off : val_off + len(payload)] = payload
    return bytes(attr)


def test_lznt1_decompression_round_trip_and_edge_cases() -> None:
    """Verify LZNT1 decompressor on compressed, raw, overlapping, and multi-chunk data."""
    assert decompress_lznt1(b"", 1024) == b""
    assert decompress_lznt1(b"\x03\xb0\x02A\x10\x00", 0) == b""
    with pytest.raises(ValueError, match="negative"):
        decompress_lznt1(b"", -1)

    # 1. Overlapping RLE-style match + trailing 0x0000 terminator + zero padding
    rle_payload = b"A" * 200
    rle_comp = _compress_lznt1(rle_payload) + b"\x00" * 32
    assert decompress_lznt1(rle_comp, len(rle_payload)) == rle_payload

    # 2. Multi-chunk (> 4096 bytes) crossing all bit-width thresholds + incompressible raw chunk
    rng_bytes = bytes((i * 73 + 19) & 0xFF for i in range(4096))
    rep_bytes = (b"NTFS_LZNT1_BLOCK_0123456789abcdef_" * 150)[:5000]
    combined = rep_bytes + rng_bytes + (b"Z" * 3500)
    comp = _compress_lznt1(combined)
    assert decompress_lznt1(comp, len(combined)) == combined

    # 3. Uncompressed chunk bounded cleanly by max_output_bytes
    raw_chunk = (0x3000 | 99).to_bytes(2, "little") + b"X" * 100
    assert decompress_lznt1(raw_chunk, 42) == b"X" * 42


def test_lznt1_bomb_guard_and_malformed_token_rejection() -> None:
    """Verify strict bomb guard and malformed LZNT1 stream rejection."""
    bomb = _compress_lznt1(b"B" * 16384)
    with pytest.raises(Lznt1DecompressionError, match="max_output_bytes"):
        decompress_lznt1(bomb, max_output_bytes=1024)

    # Copy token at start of chunk (pos_in_chunk == 0)
    bad_start = (0xB003).to_bytes(2, "little") + b"\x01\x00\x00\x00"
    with pytest.raises(Lznt1DecompressionError, match="start of chunk"):
        decompress_lznt1(bad_start, 1024)

    # Invalid back-offset exceeding pos_in_chunk (1 literal byte, displacement = 2)
    bad_disp = (0xB003).to_bytes(2, "little") + b"\x02A" + (1 << 12).to_bytes(2, "little")
    with pytest.raises(Lznt1DecompressionError, match="displacement"):
        decompress_lznt1(bad_disp, 1024)

    # Truncated chunk payload
    trunc = (0xB010).to_bytes(2, "little") + b"\x00A"
    with pytest.raises(Lznt1DecompressionError, match="Truncated"):
        decompress_lznt1(trunc, 1024)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ntdll LZNT1 oracle only on Windows")
def test_lznt1_matches_windows_ntdll_rtl_compress_buffer() -> None:
    """Cross-verify decompress_lznt1 against Windows ntdll.RtlCompressBuffer."""
    windll = getattr(ctypes, "windll", None)
    assert windll is not None
    ntdll = windll.ntdll
    compression_format_lznt1 = 0x0002

    ws_size = ctypes.c_uint32()
    frag_ws_size = ctypes.c_uint32()
    status = ntdll.RtlGetCompressionWorkSpaceSize(
        compression_format_lznt1,
        ctypes.byref(ws_size),
        ctypes.byref(frag_ws_size),
    )
    assert status == 0
    workspace = ctypes.create_string_buffer(ws_size.value)

    samples = [
        b"Windows NTFS LZNT1 test string! " * 80,
        bytes((i * 131 + 7) & 0xFF for i in range(4096))
        + (b"COMPRESS_ME_" * 700)
        + os.urandom(3000)
        + (b"\x00" * 5000),
        b"A" * 65536,
    ]

    for raw in samples:
        src_buf = ctypes.create_string_buffer(raw, len(raw))
        dst_cap = len(raw) + 4096
        dst_buf = ctypes.create_string_buffer(dst_cap)
        final_size = ctypes.c_uint32()
        rc = ntdll.RtlCompressBuffer(
            compression_format_lznt1,
            src_buf,
            len(raw),
            dst_buf,
            dst_cap,
            4096,
            ctypes.byref(final_size),
            workspace,
        )
        assert rc == 0
        win_compressed = dst_buf.raw[: final_size.value]
        assert decompress_lznt1(win_compressed, len(raw)) == raw


def test_mft_record_separates_encryption_from_compression() -> None:
    """Verify MftRecord separates is_encrypted ($EFS/0x4000) from is_compressed (0x0001/0x0800)."""
    # 1. Compressed non-resident record via compression_unit=4
    comp_rec_bytes = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("comp.txt", parent_ref=5),
            _make_compressed_nonresident_attr([(40, 2), (-1, 14)], real_size=1000),
        ],
    )
    comp_rec = MftRecord.from_bytes(comp_rec_bytes, sector_size=512, record_number=20)
    assert comp_rec.is_compressed is True
    assert comp_rec.is_encrypted is False
    assert comp_rec.is_compressed_or_encrypted is True
    assert comp_rec.compression_unit_shift == 4

    # 2. EFS-encrypted via $EFS utility stream (even if compressed flag is also set!)
    efs_rec_bytes = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("efs.txt", parent_ref=5),
            _make_compressed_nonresident_attr([(40, 2), (-1, 14)], real_size=1000),
            _make_efs_logged_utility_attr(),
        ],
    )
    efs_rec = MftRecord.from_bytes(efs_rec_bytes, sector_size=512, record_number=21)
    assert efs_rec.is_encrypted is True
    assert efs_rec.is_compressed is False
    assert efs_rec.is_compressed_or_encrypted is True


def test_ntfs_compressed_multi_unit_sparse_and_efs_recovery(tmp_path: Path) -> None:
    """Recover multi-unit LZNT1+uncompressed+sparse NTFS files and refuse EFS."""
    # Build 512-byte/cluster NTFS volume: CU=16 clusters => 8192 bytes/CU
    img = bytearray(512 * 512)
    img[0:11] = b"\xeb\x52\x90NTFS    "
    struct.pack_into("<H", img, 11, 512)
    img[13] = 1  # 512 B/cluster
    struct.pack_into("<Q", img, 40, 511)
    struct.pack_into("<q", img, 48, 4)  # $MFT at cluster 4
    struct.pack_into("<q", img, 56, 480)
    img[64] = 0xF6  # 1024B MFT record
    img[510:512] = b"\x55\xaa"

    mft_base = 4 * 512
    # Record 0: $MFT covering clusters 4..47 (22 records)
    img[mft_base : mft_base + 1024] = _encode_ntfs_mft_record(
        attrs=[
            _make_filename_attr("$MFT", parent_ref=5),
            _make_nonresident_data_attr([(4, 44)], real_size=44 * 512),
        ]
    )
    # Record 5: root
    img[mft_base + 5 * 1024 : mft_base + 6 * 1024] = _encode_ntfs_mft_record(
        attrs=[_make_filename_attr(".", parent_ref=5)]
    )
    # Record 6: $Bitmap (clusters 0..49 allocated, >= 50 free)
    bitmap_bytes = bytearray(64)
    for c in range(50):
        bitmap_bytes[c >> 3] |= 1 << (c & 7)
    # Mark cluster 200 as allocated for overwritten test
    bitmap_bytes[200 >> 3] |= 1 << (200 & 7)
    img[mft_base + 6 * 1024 : mft_base + 7 * 1024] = _encode_ntfs_mft_record(
        attrs=[
            _make_filename_attr("$Bitmap", parent_ref=5),
            _make_resident_data_attr(bytes(bitmap_bytes)),
        ]
    )

    # File A (Record 16): Multi-unit compressed file (CU0 raw 8192B + CU1 sparse 8192B + CU2 LZNT1)
    cu0_raw = bytes((i * 97 + 11) & 0xFF for i in range(8192))
    cu1_sparse = b"\x00" * 8192
    cu2_plain = (b"MULTI_UNIT_LZNT1_TAIL_" * 250)[:5000]
    cu2_comp = _compress_lznt1(cu2_plain)
    cu2_clusters = (len(cu2_comp) + 511) // 512
    assert cu2_clusters < 16

    full_multi = cu0_raw + cu1_sparse + cu2_plain
    # Merge CU0 (16 clusters at LCN 60) and CU2 (cu2_clusters at LCN 76) with CU1 sparse in between
    img[60 * 512 : 60 * 512 + 8192] = cu0_raw
    img[90 * 512 : 90 * 512 + len(cu2_comp)] = cu2_comp
    img[mft_base + 16 * 1024 : mft_base + 17 * 1024] = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("multi_unit.bin", parent_ref=5),
            _make_compressed_nonresident_attr(
                [(60, 16), (-1, 16), (90, cu2_clusters), (-1, 16 - cu2_clusters)],
                real_size=len(full_multi),
                compression_unit=4,
            ),
        ],
    )

    # File B (Record 17): Deleted compressed PNG validated by structural PNG validator
    png_plain = create_minimal_png() + (b"\x00" * 2048)
    png_comp = _compress_lznt1(png_plain)
    png_clus = (len(png_comp) + 511) // 512
    assert png_clus < 16
    img[120 * 512 : 120 * 512 + len(png_comp)] = png_comp
    img[mft_base + 17 * 1024 : mft_base + 18 * 1024] = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("compressed_chart.png", parent_ref=5),
            _make_compressed_nonresident_attr(
                [(120, png_clus), (-1, 16 - png_clus)],
                real_size=len(png_plain),
                compression_unit=4,
            ),
        ],
    )

    # File C (Record 18): EFS-encrypted file (must be refused!)
    img[mft_base + 18 * 1024 : mft_base + 19 * 1024] = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("secret.efs", parent_ref=5),
            _make_compressed_nonresident_attr([(150, 2), (-1, 14)], real_size=1000),
            _make_efs_logged_utility_attr(),
        ],
    )

    # File D (Record 19): Corrupt compressed stream (zeroed cluster -> truncated LZNT1)
    img[mft_base + 19 * 1024 : mft_base + 20 * 1024] = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("corrupt_comp.bin", parent_ref=5),
            _make_compressed_nonresident_attr([(170, 1), (-1, 15)], real_size=1024),
        ],
    )

    # File E (Record 20): Overwritten compressed file (cluster 200 marked allocated in $Bitmap)
    img[200 * 512 : 200 * 512 + len(png_comp)] = png_comp
    img[mft_base + 20 * 1024 : mft_base + 21 * 1024] = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("overwritten_comp.bin", parent_ref=5),
            _make_compressed_nonresident_attr(
                [(200, png_clus), (-1, 16 - png_clus)], real_size=500
            ),
        ],
    )

    img_path = tmp_path / "ntfs_compressed_multi.img"
    img_path.write_bytes(bytes(img))

    out_dir = tmp_path / "extracted"
    out_dir.mkdir()
    writer = RecoveryDestinationWriter()

    with DiskImageReader(img_path) as reader:
        cands = NtfsFileSystem().recover_candidates(reader)
        by_name = {c.filename: c for c in cands}

        # Verify File A (multi-unit raw + sparse + LZNT1)
        multi = by_name["multi_unit.bin"]
        assert multi.status == CandidateStatus.METADATA_RECOVERED
        assert multi.size_bytes == len(full_multi)
        assert multi.sha256_hash == hashlib.sha256(full_multi).hexdigest()
        assert multi.ntfs_compression_unit == 16
        assert multi.ntfs_cluster_size == 512
        assert read_candidate_preview_bytes(reader, multi, 256) == full_multi[:256]

        res_multi = writer.write_candidate(multi, out_dir / "multi_unit.bin", reader.read_at)
        assert res_multi.is_successful
        assert res_multi.hash_verified
        assert (out_dir / "multi_unit.bin").read_bytes() == full_multi

        # Verify File B (compressed PNG validates structure & recovers exact bytes)
        png_c = by_name["compressed_chart.png"]
        assert png_c.status == CandidateStatus.STRUCTURE_VALIDATED
        assert png_c.sha256_hash == hashlib.sha256(png_plain).hexdigest()
        res_png = writer.write_candidate(png_c, out_dir / "compressed_chart.png", reader.read_at)
        assert res_png.is_successful
        assert res_png.hash_verified
        assert (out_dir / "compressed_chart.png").read_bytes() == png_plain

        # Verify File C (EFS strictly refused)
        efs_c = by_name["secret.efs"]
        assert efs_c.status == CandidateStatus.UNVERIFIED
        assert efs_c.allocation_state == AllocationState.UNRECOVERABLE
        assert efs_c.sha256_hash is None
        assert "without user keys" in efs_c.status_reason.lower()

        # Verify File D (corrupt LZNT1 rejected cleanly)
        bad_c = by_name["corrupt_comp.bin"]
        assert bad_c.status == CandidateStatus.UNVERIFIED
        assert bad_c.allocation_state == AllocationState.DAMAGED_METADATA
        assert bad_c.sha256_hash is None

        # Verify File E (overwritten compressed rejected via $Bitmap)
        over_c = by_name["overwritten_comp.bin"]
        assert over_c.status == CandidateStatus.UNVERIFIED
        assert over_c.allocation_state == AllocationState.OVERWRITTEN
