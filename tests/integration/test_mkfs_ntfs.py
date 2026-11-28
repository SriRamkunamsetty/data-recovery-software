"""Integration tests for M22 NTFS MFT signature scan, EFS/compression refusal, and oracle."""

from __future__ import annotations

import hashlib
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from recoverx.domain.enums import AllocationState, CandidateStatus
from recoverx.filesystems.ntfs.parser import NtfsFileSystem
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.services.destination_writer import RecoveryDestinationWriter
from tests.integration.test_ntfs_end_to_end import (
    _encode_ntfs_mft_record,
    _make_filename_attr,
    _make_resident_data_attr,
)
from tests.unit.test_ntfs_recovery import (
    _compress_lznt1,
    _make_compressed_nonresident_attr,
)

HAS_MKNTFS = shutil.which("mkntfs") is not None


@pytest.mark.skipif(not HAS_MKNTFS, reason="mkntfs is not installed on this host")
def test_mkntfs_generated_volume_detection(tmp_path: Path) -> None:
    """Verify official mkntfs volume formatting is detected and parsed safely."""
    img_path = tmp_path / "mkntfs.img"
    with open(img_path, "wb") as f:
        f.seek(32 * 1024 * 1024 - 1)
        f.write(b"\x00")
    res = subprocess.run(
        ["mkntfs", "-F", "-L", "ORACLE_NTFS", str(img_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr

    fs = NtfsFileSystem()
    with DiskImageReader(img_path) as reader:
        assert fs.detect(reader)
        info = fs.get_fs_info(reader)
        assert info is not None
        assert "ORACLE_NTFS" in info.volume_label


def test_ntfs_mft_signature_scan_and_compressed_efs_refusal(tmp_path: Path) -> None:
    """M22: Recover orphaned FILE records when $MFT start is wiped; refuse compressed/EFS."""
    img = bytearray(128 * 512)
    img[0:11] = b"\xeb\x52\x90NTFS    "
    struct.pack_into("<H", img, 11, 512)
    img[13] = 1
    struct.pack_into("<Q", img, 40, 127)
    struct.pack_into("<q", img, 48, 4)  # $MFT at cluster 4 (wiped below!)
    struct.pack_into("<q", img, 56, 80)  # $MFTMirr at cluster 80 (also wiped)
    img[64] = 0xF6  # 1024B MFT record
    img[510:512] = b"\x55\xaa"

    # Place an orphaned deleted resident record at sector 50 (offset 25600), with MFT start wiped!
    payload = b"ORPHANED_NTFS_MFT_SCAN_OK"
    orphan_rec = bytearray(
        _encode_ntfs_mft_record(
            is_in_use=False,
            attrs=[
                _make_filename_attr("orphan.txt", parent_ref=5),
                _make_resident_data_attr(payload),
            ],
        )
    )
    struct.pack_into("<I", orphan_rec, 44, 22)  # NTFS 3.1+ record number >= 16
    img[50 * 512 : 50 * 512 + 1024] = orphan_rec

    # Place an EFS-encrypted record (flagged 0x4000 on $DATA) at sector 54 (record 23)
    efs_data_attr = bytearray(_make_resident_data_attr(b"\xde\xad\xbe\xef" * 8))
    struct.pack_into("<H", efs_data_attr, 12, 0x4000)  # ATTRIBUTE_FLAG_ENCRYPTED
    efs_rec = bytearray(
        _encode_ntfs_mft_record(
            is_in_use=False,
            attrs=[
                _make_filename_attr("secret_efs.docx", parent_ref=5),
                bytes(efs_data_attr),
            ],
        )
    )
    struct.pack_into("<I", efs_rec, 44, 23)
    img[54 * 512 : 54 * 512 + 1024] = efs_rec

    # Place a compressed non-resident record (flagged 0x0001 + CU=4 on $DATA) at sector 58 (rec 24)
    log_plain = b"COMPRESSED_NTFS_LOG_ENTRY_OK_" * 40
    log_comp = _compress_lznt1(log_plain)
    log_clus = (len(log_comp) + 511) // 512
    assert log_clus < 16
    img[90 * 512 : 90 * 512 + len(log_comp)] = log_comp
    comp_attr = _make_compressed_nonresident_attr(
        [(90, log_clus), (-1, 16 - log_clus)],
        real_size=len(log_plain),
        compression_unit=4,
    )
    comp_rec = bytearray(
        _encode_ntfs_mft_record(
            is_in_use=False,
            attrs=[
                _make_filename_attr("compressed.log", parent_ref=5),
                comp_attr,
            ],
        )
    )
    struct.pack_into("<I", comp_rec, 44, 24)
    img[58 * 512 : 58 * 512 + 1024] = comp_rec

    img_path = tmp_path / "ntfs_mft_scan.img"
    img_path.write_bytes(bytes(img))

    out_dir = tmp_path / "recovered"
    out_dir.mkdir()

    with DiskImageReader(img_path) as reader:
        cands = NtfsFileSystem().recover_candidates(reader)
        by_name = {c.filename: c for c in cands}

        assert "orphan.txt" in by_name
        assert by_name["orphan.txt"].allocation_state == AllocationState.DAMAGED_METADATA
        assert "signature scan" in by_name["orphan.txt"].notes
        assert by_name["orphan.txt"].sha256_hash == hashlib.sha256(payload).hexdigest()

        assert "secret_efs.docx" in by_name
        assert by_name["secret_efs.docx"].status == CandidateStatus.UNVERIFIED
        assert by_name["secret_efs.docx"].allocation_state == AllocationState.UNRECOVERABLE
        assert by_name["secret_efs.docx"].sha256_hash is None
        assert "without user keys" in by_name["secret_efs.docx"].status_reason.lower()

        assert "compressed.log" in by_name
        comp_cand = by_name["compressed.log"]
        # With $MFT/$Bitmap wiped, non-resident compressed clusters cannot be proven free
        assert comp_cand.allocation_state == AllocationState.OVERWRITTEN
        assert comp_cand.ntfs_compression_unit == 16
        assert "not supported" not in comp_cand.status_reason.lower()


def test_ntfs_compressed_recovery_and_efs_refusal_with_bitmap(tmp_path: Path) -> None:
    """Recover non-encrypted LZNT1 compressed NTFS file while refusing EFS-encrypted file."""
    img = bytearray(128 * 512)
    img[0:11] = b"\xeb\x52\x90NTFS    "
    struct.pack_into("<H", img, 11, 512)
    img[13] = 1
    struct.pack_into("<Q", img, 40, 127)
    struct.pack_into("<q", img, 48, 4)  # $MFT at cluster 4
    struct.pack_into("<q", img, 56, 48)
    img[64] = 0xF6
    img[510:512] = b"\x55\xaa"

    mft_base = 4 * 512
    img[mft_base : mft_base + 1024] = _encode_ntfs_mft_record(
        attrs=[
            _make_filename_attr("$MFT", parent_ref=5),
            _make_compressed_nonresident_attr(
                [(4, 40)], real_size=40 * 512, compression_unit=0, flags=0
            ),
        ]
    )
    img[mft_base + 5 * 1024 : mft_base + 6 * 1024] = _encode_ntfs_mft_record(
        attrs=[_make_filename_attr(".", parent_ref=5)]
    )
    bitmap_bytes = bytearray(16)
    for c in range(44):
        bitmap_bytes[c >> 3] |= 1 << (c & 7)
    img[mft_base + 6 * 1024 : mft_base + 7 * 1024] = _encode_ntfs_mft_record(
        attrs=[
            _make_filename_attr("$Bitmap", parent_ref=5),
            _make_resident_data_attr(bytes(bitmap_bytes)),
        ]
    )

    efs_data_attr = bytearray(_make_resident_data_attr(b"\xde\xad\xbe\xef" * 8))
    struct.pack_into("<H", efs_data_attr, 12, 0x4000)
    img[mft_base + 16 * 1024 : mft_base + 17 * 1024] = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("secret_efs.docx", parent_ref=5),
            bytes(efs_data_attr),
        ],
    )

    log_plain = b"COMPRESSED_NTFS_LOG_ENTRY_OK_" * 40
    log_comp = _compress_lznt1(log_plain)
    log_clus = (len(log_comp) + 511) // 512
    img[90 * 512 : 90 * 512 + len(log_comp)] = log_comp
    img[mft_base + 17 * 1024 : mft_base + 18 * 1024] = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("compressed.log", parent_ref=5),
            _make_compressed_nonresident_attr(
                [(90, log_clus), (-1, 16 - log_clus)],
                real_size=len(log_plain),
                compression_unit=4,
            ),
        ],
    )

    img_path = tmp_path / "ntfs_comp_with_bitmap.img"
    img_path.write_bytes(bytes(img))
    out_dir = tmp_path / "recovered"
    out_dir.mkdir()

    with DiskImageReader(img_path) as reader:
        cands = NtfsFileSystem().recover_candidates(reader)
        by_name = {c.filename: c for c in cands}

        assert by_name["secret_efs.docx"].status == CandidateStatus.UNVERIFIED
        assert by_name["secret_efs.docx"].allocation_state == AllocationState.UNRECOVERABLE
        assert "without user keys" in by_name["secret_efs.docx"].status_reason.lower()

        comp_cand = by_name["compressed.log"]
        assert comp_cand.status == CandidateStatus.METADATA_RECOVERED
        assert comp_cand.size_bytes == len(log_plain)
        assert comp_cand.sha256_hash == hashlib.sha256(log_plain).hexdigest()

        res = RecoveryDestinationWriter().write_candidate(
            comp_cand, out_dir / "compressed.log", reader.read_at
        )
        assert res.is_successful
        assert res.hash_verified
        assert (out_dir / "compressed.log").read_bytes() == log_plain
