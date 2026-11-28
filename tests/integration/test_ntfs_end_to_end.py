"""End-to-end integration test for NTFS resident & fragmented file recovery across SQLite v2."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

from recoverx.config import CollisionPolicy
from recoverx.infrastructure.persistence.db import DatabaseManager
from recoverx.infrastructure.persistence.repositories import CandidateRepository
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.services.session_service import SessionService


def _encode_ntfs_mft_record(
    *,
    is_in_use: bool = True,
    attrs: list[bytes],
    seq_num: int = 1,
) -> bytes:
    """Encode an NTFS MFT record with USA fixup applied."""
    rec = bytearray(1024)
    rec[0:4] = b"FILE"
    usa_offset = 48
    usa_count = 3  # 1 USN + 2 sectors (512 bytes each)
    struct.pack_into("<HH", rec, 4, usa_offset, usa_count)
    struct.pack_into("<H", rec, 16, seq_num)
    struct.pack_into("<H", rec, 18, 1)  # hard link count
    first_attr_offset = 56
    struct.pack_into("<H", rec, 20, first_attr_offset)
    struct.pack_into("<H", rec, 22, 0x0001 if is_in_use else 0x0000)
    struct.pack_into("<I", rec, 28, 1024)  # allocated size

    pos = first_attr_offset
    for attr in attrs:
        rec[pos : pos + len(attr)] = attr
        pos += len(attr)
    struct.pack_into("<I", rec, pos, 0xFFFFFFFF)
    struct.pack_into("<I", rec, 24, pos + 4)

    # Apply USA fixup
    usn = 0x1234
    struct.pack_into("<H", rec, usa_offset, usn)
    rec[usa_offset + 2 : usa_offset + 4] = rec[510:512]
    rec[usa_offset + 4 : usa_offset + 6] = rec[1022:1024]
    struct.pack_into("<H", rec, 510, usn)
    struct.pack_into("<H", rec, 1022, usn)
    return bytes(rec)


def _make_filename_attr(name: str, parent_ref: int = 5, namespace: int = 1) -> bytes:
    """Build an NTFS $FILE_NAME (0x30) resident attribute."""
    name_utf16 = name.encode("utf-16-le")
    body = bytearray(66 + len(name_utf16))
    struct.pack_into("<Q", body, 0, parent_ref)
    body[64] = len(name)
    body[65] = namespace
    body[66:] = name_utf16

    content_off = 24
    total_len = (content_off + len(body) + 7) & ~7
    attr = bytearray(total_len)
    struct.pack_into("<II", attr, 0, 0x30, total_len)
    attr[8] = 0  # resident
    struct.pack_into("<IH", attr, 16, len(body), content_off)
    attr[content_off : content_off + len(body)] = body
    return bytes(attr)


def _make_resident_data_attr(payload: bytes) -> bytes:
    """Build an NTFS resident $DATA (0x80) attribute."""
    content_off = 24
    total_len = (content_off + len(payload) + 7) & ~7
    attr = bytearray(total_len)
    struct.pack_into("<II", attr, 0, 0x80, total_len)
    attr[8] = 0  # resident
    struct.pack_into("<IH", attr, 16, len(payload), content_off)
    attr[content_off : content_off + len(payload)] = payload
    return bytes(attr)


def _make_nonresident_data_attr(runs: list[tuple[int, int]], real_size: int) -> bytes:
    """Build an NTFS non-resident $DATA (0x80) attribute from (lcn, cluster_count) runs."""
    runlist = bytearray()
    prev_lcn = 0
    for lcn, count in runs:
        delta = lcn - prev_lcn
        prev_lcn = lcn
        len_bytes = count.to_bytes(1, "little")
        off_bytes = delta.to_bytes(2, "little", signed=True)
        runlist.append((len(off_bytes) << 4) | len(len_bytes))
        runlist.extend(len_bytes)
        runlist.extend(off_bytes)
    runlist.append(0x00)

    run_off = 64
    total_len = (run_off + len(runlist) + 7) & ~7
    attr = bytearray(total_len)
    struct.pack_into("<II", attr, 0, 0x80, total_len)
    attr[8] = 1  # non-resident
    struct.pack_into("<H", attr, 32, run_off)
    struct.pack_into("<QQQ", attr, 40, ((real_size + 511) // 512) * 512, real_size, real_size)
    attr[run_off : run_off + len(runlist)] = runlist
    return bytes(attr)


def test_ntfs_resident_and_fragmented_e2e_with_sqlite_v2_resume(tmp_path: Path) -> None:
    """Scan NTFS resident + fragmented files, persist to SQLite v2, reload, and recover."""
    # Build 256-sector (128 KiB) NTFS volume with 512-byte sectors and 1-sector clusters
    img = bytearray(256 * 512)
    img[0:11] = b"\xeb\x52\x90NTFS    "
    struct.pack_into("<H", img, 11, 512)
    img[13] = 1  # 1 sector per cluster = 512 bytes/cluster
    struct.pack_into("<Q", img, 40, 255)
    struct.pack_into("<q", img, 48, 4)  # MFT at cluster 4 (offset 2048)
    struct.pack_into("<q", img, 56, 100)
    img[64] = 0xF6  # 1024-byte MFT records
    img[510:512] = b"\x55\xaa"

    frag_part1 = b"FRAGMENT_ONE_" * 40  # 520 bytes (> 1 cluster)
    frag_part2 = b"FRAGMENT_TWO_" * 40  # 520 bytes
    frag_full = frag_part1 + frag_part2
    real_frag_size = len(frag_full)  # 1040 bytes -> 2 clusters + 16 bytes -> 3 clusters

    # Place run1 (2 clusters) at LCN 50..51, run2 (1 cluster) at LCN 80
    img[50 * 512 : 50 * 512 + 1024] = frag_full[:1024]
    img[80 * 512 : 80 * 512 + len(frag_full[1024:])] = frag_full[1024:]

    mft_base = 4 * 512
    # Record 0: $MFT itself with non-resident $DATA covering clusters 4..43 (20 MFT records)
    rec0 = _encode_ntfs_mft_record(
        attrs=[
            _make_filename_attr("$MFT", parent_ref=5),
            _make_nonresident_data_attr([(4, 40)], real_size=40 * 512),
        ]
    )
    img[mft_base : mft_base + 1024] = rec0

    # Record 5: root dir
    rec5 = _encode_ntfs_mft_record(attrs=[_make_filename_attr(".", parent_ref=5)])
    img[mft_base + 5 * 1024 : mft_base + 6 * 1024] = rec5

    # Record 16: deleted resident file (spans across sector 510 boundary to exercise USA fixup!)
    long_resident = b"R" * 480 + b"BOUNDARY_FIXUP_OK"
    rec16 = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("resident.txt", parent_ref=5),
            _make_resident_data_attr(long_resident),
        ],
    )
    img[mft_base + 16 * 1024 : mft_base + 17 * 1024] = rec16

    # Record 17: deleted fragmented non-resident file (2 non-contiguous runs)
    rec17 = _encode_ntfs_mft_record(
        is_in_use=False,
        attrs=[
            _make_filename_attr("fragmented.bin", parent_ref=5),
            _make_nonresident_data_attr([(50, 2), (80, 1)], real_size=real_frag_size),
        ],
    )
    img[mft_base + 17 * 1024 : mft_base + 18 * 1024] = rec17

    img_path = tmp_path / "ntfs_e2e.img"
    img_path.write_bytes(bytes(img))

    db_path = tmp_path / "sessions.db"
    db = DatabaseManager(db_path)
    session_svc = SessionService(db, resolver=FakeVolumeIdentityResolver())

    with DiskImageReader(img_path) as reader:
        session = session_svc.create_session(
            source_path=str(img_path),
            source_device=reader,
            name="NTFS E2E",
        )
        scan_res = session_svc.run_scan(
            session_id=session.session_id,
            device=reader,
            enable_carving=False,
            scan_lost_volumes=False,
        )
    assert len(scan_res.candidates) >= 2
    db.close()

    # Re-open DB (simulating resume) and recover persisted candidates
    db2 = DatabaseManager(db_path)
    session_svc2 = SessionService(db2, resolver=FakeVolumeIdentityResolver())
    persisted = CandidateRepository(db2.connection).get_by_session(session.session_id)
    targets = [c for c in persisted if c.filename in {"resident.txt", "fragmented.bin"}]
    assert len(targets) == 2

    out_dir = tmp_path / "recovered"
    out_dir.mkdir()
    with DiskImageReader(img_path) as reader2:
        results = session_svc2.recover_candidates(
            session_id=session.session_id,
            device=reader2,
            candidate_ids=[c.candidate_id for c in targets],
            destination_dir=out_dir,
            collision_policy=CollisionPolicy.RENAME,
        )

    assert len(results) == 2
    assert all(r.is_successful for r in results)

    by_id = {c.candidate_id: c.filename for c in targets}
    res_by_name = {by_id[r.candidate_id]: r for r in results}
    assert Path(res_by_name["resident.txt"].destination_path).read_bytes() == long_resident
    assert Path(res_by_name["fragmented.bin"].destination_path).read_bytes() == frag_full
    assert res_by_name["fragmented.bin"].actual_sha256 == hashlib.sha256(frag_full).hexdigest()
    db2.close()
