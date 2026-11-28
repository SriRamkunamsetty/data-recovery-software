"""Unit tests for DiskImageReader bounds checking, VHD, E01, and lifecycle."""

import hashlib
import struct
import sys
import threading
import zlib
from pathlib import Path

import pytest

from recoverx.domain.enums import DeviceTriageStatus
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    DeviceReadError,
)
from recoverx.infrastructure.storage.ewf import EWF_COMPRESSED_FLAG, EWF_SIGNATURE
from recoverx.infrastructure.storage.fixtures import SyntheticImageBuilder
from recoverx.infrastructure.storage.image import DiskImageReader


@pytest.fixture
def test_image(tmp_path: Path) -> Path:
    builder = SyntheticImageBuilder(total_size_bytes=10000, fill_byte=b"\x00")
    builder.add_file("greeting.bin", b"DATA_AT_100", offset=100)
    manifest = builder.build(tmp_path / "disk.img")
    return manifest.image_path


def test_disk_image_reader_properties(test_image: Path) -> None:
    with DiskImageReader(test_image, logical_sector_size=512) as reader:
        assert reader.size_bytes == 10000
        assert reader.logical_sector_size == 512
        assert reader.total_sectors == 20  # ceil(10000 / 512)
        assert not reader.is_closed
        assert reader.device_info.triage_status == DeviceTriageStatus.SUPPORTED_FILESYSTEM
        assert reader.identity.capacity_bytes == 10000


def test_disk_image_reader_successful_reads(test_image: Path) -> None:
    with DiskImageReader(test_image) as reader:
        # Read exact content placed by builder
        data = reader.read_at(100, 11)
        assert data == b"DATA_AT_100"

        # Read length 0 returns empty bytes
        empty = reader.read_at(500, 0)
        assert empty == b""

        # Read up to the exact last byte
        tail = reader.read_at(9990, 10)
        assert len(tail) == 10


def test_negative_offset_and_length_raise(test_image: Path) -> None:
    with DiskImageReader(test_image) as reader:
        with pytest.raises(DeviceOutOfBoundsError, match="Offset cannot be negative"):
            reader.read_at(-1, 10)

        with pytest.raises(DeviceOutOfBoundsError, match="Length cannot be negative"):
            reader.read_at(10, -1)


def test_out_of_bounds_raises_before_io(test_image: Path) -> None:
    with DiskImageReader(test_image) as reader:
        # Range extends past capacity by 1 byte
        with pytest.raises(DeviceOutOfBoundsError, match="exceeds device capacity"):
            reader.read_at(9995, 10)

        # Offset exactly at capacity
        with pytest.raises(DeviceOutOfBoundsError, match="exceeds device capacity"):
            reader.read_at(10000, 1)

        # Huge offset
        with pytest.raises(DeviceOutOfBoundsError, match="exceeds device capacity"):
            reader.read_at(20000, 10)


def test_integer_overflow_safety(test_image: Path) -> None:
    with DiskImageReader(test_image) as reader:
        # Enormous numbers that would wrap in 64-bit C arithmetic
        with pytest.raises(DeviceOutOfBoundsError):
            reader.read_at(sys.maxsize, 100)

        with pytest.raises(DeviceOutOfBoundsError):
            reader.read_at(100, sys.maxsize)


def test_closed_reader_raises(test_image: Path) -> None:
    reader = DiskImageReader(test_image)
    reader.close()
    assert reader.is_closed

    with pytest.raises(DeviceClosedError, match="closed"):
        reader.read_at(0, 10)

    # Calling close again is safe and idempotent
    reader.close()


def _build_vhd_footer(
    disk_type: int,
    data_offset: int = 0xFFFFFFFFFFFFFFFF,
    current_size: int = 0,
) -> bytes:
    footer = bytearray(512)
    footer[0:8] = b"conectix"
    struct.pack_into(">Q", footer, 16, data_offset)
    struct.pack_into(">Q", footer, 48, current_size)
    struct.pack_into(">I", footer, 60, disk_type)
    return bytes(footer)


def _build_dynamic_vhd(
    blocks: list[tuple[dict[int, bytes], bytes] | None],
    block_size: int = 4096,
    logical_size: int | None = None,
    max_table_entries: int | None = None,
) -> bytes:
    """Build a synthetic Dynamic VHD (DiskType=3) byte image.

    Each element of `blocks` is either:
    - None for a sparse (unallocated, 0xFFFFFFFF) block
    - (sector_map, unset_fill) where `sector_map` maps in-block sector index -> 512B data
      (sectors not in `sector_map` have bitmap bit 0 and payload filled with `unset_fill`).
    """
    num_blocks = len(blocks)
    table_entries = max_table_entries if max_table_entries is not None else num_blocks
    if logical_size is None:
        logical_size = num_blocks * block_size

    sectors_per_block = block_size // 512
    bitmap_bytes_len = (sectors_per_block + 7) // 8
    bitmap_padded_len = ((bitmap_bytes_len + 511) // 512) * 512

    footer = _build_vhd_footer(disk_type=3, data_offset=512, current_size=logical_size)

    table_offset = 1536
    bat_raw_len = table_entries * 4
    bat_padded_len = ((bat_raw_len + 511) // 512) * 512

    dyn_header = bytearray(1024)
    dyn_header[0:8] = b"cxsparse"
    struct.pack_into(">Q", dyn_header, 16, table_offset)
    struct.pack_into(">I", dyn_header, 28, table_entries)
    struct.pack_into(">I", dyn_header, 32, block_size)

    bat = bytearray(bat_padded_len)
    blocks_data = bytearray()
    next_sector = (table_offset + bat_padded_len) // 512

    for idx, block_spec in enumerate(blocks):
        if block_spec is None:
            struct.pack_into(">I", bat, idx * 4, 0xFFFFFFFF)
            continue

        sector_map, unset_fill = block_spec
        struct.pack_into(">I", bat, idx * 4, next_sector)

        bitmap = bytearray(bitmap_padded_len)
        payload = bytearray()
        for sec in range(sectors_per_block):
            if sec in sector_map:
                bitmap[sec >> 3] |= 0x80 >> (sec & 7)
                sec_bytes = sector_map[sec]
                assert len(sec_bytes) == 512
                payload.extend(sec_bytes)
            else:
                # Non-zero garbage on disk for unset bitmap sectors must read back as zeros
                payload.extend(unset_fill * 512)

        blocks_data.extend(bitmap)
        blocks_data.extend(payload)
        next_sector += (bitmap_padded_len + block_size) // 512

    return footer + bytes(dyn_header) + bytes(bat) + bytes(blocks_data) + footer


def test_fixed_vhd_footer_exposes_logical_capacity(tmp_path: Path) -> None:
    """Fixed VHD footer (DiskType=2) is excluded from logical capacity."""
    vhd_path = tmp_path / "fixed.vhd"
    payload = b"ABCD" * 512  # 2048 bytes of disk data
    vhd_path.write_bytes(payload + _build_vhd_footer(disk_type=2))

    with DiskImageReader(vhd_path) as reader:
        assert reader.size_bytes == 2048
        assert reader.read_at(0, 8) == b"ABCDABCD"
        assert reader.read_at(2040, 8) == b"ABCDABCD"
        with pytest.raises(DeviceOutOfBoundsError):
            reader.read_at(2048, 1)


def test_differencing_vhd_rejected(tmp_path: Path) -> None:
    """Differencing (4) VHDs fail loudly with actionable error."""
    vhd_path = tmp_path / "diff.vhd"
    vhd_path.write_bytes((b"\x00" * 512) + _build_vhd_footer(disk_type=4))

    with pytest.raises(
        DeviceReadError,
        match=r"Differencing VHD chains require parent image and are not supported\.",
    ):
        DiskImageReader(vhd_path)


def test_corrupt_dynamic_vhd_rejected(tmp_path: Path) -> None:
    """Dynamic VHD (3) missing valid cxsparse header or with invalid fields fails loudly."""
    vhd_path = tmp_path / "corrupt_dyn.vhd"
    vhd_path.write_bytes((b"\x00" * 512) + _build_vhd_footer(disk_type=3, data_offset=512))

    with pytest.raises(DeviceReadError):
        DiskImageReader(vhd_path)

    # Non-power-of-two block size
    bad_block_vhd = tmp_path / "bad_block_size.vhd"
    raw = bytearray(_build_dynamic_vhd(blocks=[None], block_size=4096))
    struct.pack_into(">I", raw, 512 + 32, 3000)
    bad_block_vhd.write_bytes(bytes(raw))
    with pytest.raises(DeviceReadError, match="power-of-two"):
        DiskImageReader(bad_block_vhd)

    # Excessive MaxTableEntries
    bad_entries_vhd = tmp_path / "bad_entries.vhd"
    raw2 = bytearray(_build_dynamic_vhd(blocks=[None], block_size=4096))
    struct.pack_into(">I", raw2, 512 + 28, 2_000_001)
    bad_entries_vhd.write_bytes(bytes(raw2))
    with pytest.raises(DeviceReadError, match="MaxTableEntries"):
        DiskImageReader(bad_entries_vhd)


def test_dynamic_vhd_sparse_and_partial_bitmap_blocks(tmp_path: Path) -> None:
    """Dynamic VHD reads allocated sectors, zero-fills sparse blocks & unset bitmap bits."""
    block_size = 4096  # 8 sectors of 512 bytes per block
    sec0 = b"BOOTSECT" + b"\x11" * 504
    sec2 = b"SECTOR_2" + b"\x22" * 504
    sec5 = b"SECTOR_5" + b"\x55" * 504
    blk2_secs = {i: bytes([0xA0 + i]) * 512 for i in range(8)}

    vhd_bytes = _build_dynamic_vhd(
        blocks=[
            ({0: sec0, 2: sec2, 5: sec5}, b"\xee"),  # partial bitmap, garbage in unset sectors
            None,  # sparse block
            (blk2_secs, b"\x00"),  # fully allocated block
        ],
        block_size=block_size,
    )
    vhd_path = tmp_path / "dynamic.vhd"
    vhd_path.write_bytes(vhd_bytes)

    expected = bytearray(3 * block_size)
    expected[0:512] = sec0
    expected[2 * 512 : 3 * 512] = sec2
    expected[5 * 512 : 6 * 512] = sec5
    # block 1 remains all zeros
    for i in range(8):
        start = 2 * block_size + i * 512
        expected[start : start + 512] = blk2_secs[i]

    with DiskImageReader(vhd_path) as reader:
        assert reader.size_bytes == 3 * block_size
        assert reader.identity.sector0_hash == hashlib.sha256(sec0).hexdigest()
        assert reader.read_at(0, 3 * block_size) == bytes(expected)
        # Cross-boundary read spanning block 0 -> sparse block 1 -> block 2
        cross = reader.read_at(5 * 512 + 100, block_size + 512)
        assert cross == bytes(expected[5 * 512 + 100 : 5 * 512 + 100 + block_size + 512])
        with pytest.raises(DeviceOutOfBoundsError):
            reader.read_at(3 * block_size, 1)


def _ewf_desc(
    sec_type: bytes,
    cur_offset: int,
    next_offset: int,
    size: int,
    corrupt_checksum: bool = False,
) -> bytes:
    desc = bytearray(76)
    desc[0 : len(sec_type)] = sec_type
    struct.pack_into("<QQ", desc, 16, next_offset, size)
    adler = zlib.adler32(desc[:72]) & 0xFFFFFFFF
    if corrupt_checksum:
        adler ^= 0x12345678
    struct.pack_into("<I", desc, 72, adler)
    return bytes(desc)


def _build_ewf_segment(
    seg_num: int,
    chunks_spec: list[tuple[bytes, bool, bool]],
    *,
    volume_info: tuple[int, int, int, int] | None = None,
    terminator: bytes = b"done",
    use_base_offset: bool = False,
    include_table2: bool = True,
) -> bytes:
    """Build a synthetic EWF v1 segment file.

    `chunks_spec` entries are `(chunk_bytes, compress, append_uncompressed_adler)`.
    `volume_info` is `(total_chunks, sectors_per_chunk, bytes_per_sector, total_sectors)`.
    """
    buf = bytearray()
    buf.extend(EWF_SIGNATURE)
    buf.append(1)
    buf.extend(struct.pack("<H", seg_num))
    buf.extend(b"\x00\x00")

    if volume_info is not None:
        total_chunks, spc, bps, total_sectors = volume_info
        vol_payload = bytearray(1052)
        struct.pack_into("<IIIIQ", vol_payload, 0, 1, total_chunks, spc, bps, total_sectors)
        cur_off = len(buf)
        sec_size = 76 + len(vol_payload)
        buf.extend(_ewf_desc(b"volume", cur_off, cur_off + sec_size, sec_size))
        buf.extend(vol_payload)

    sectors_sec_off = len(buf)
    sectors_data_start = sectors_sec_off + 76
    sectors_payload = bytearray()
    raw_offsets: list[tuple[int, bool]] = []

    base_off = sectors_data_start if use_base_offset else 0

    for chunk_bytes, compress, append_adler in chunks_spec:
        abs_chunk_off = sectors_data_start + len(sectors_payload)
        rel_off = abs_chunk_off - base_off
        raw_offsets.append((rel_off, compress))
        if compress:
            sectors_payload.extend(zlib.compress(chunk_bytes))
        else:
            sectors_payload.extend(chunk_bytes)
            if append_adler:
                adler = zlib.adler32(chunk_bytes) & 0xFFFFFFFF
                sectors_payload.extend(struct.pack("<I", adler))

    sectors_sec_size = 76 + len(sectors_payload)
    buf.extend(
        _ewf_desc(
            b"sectors",
            sectors_sec_off,
            sectors_sec_off + sectors_sec_size,
            sectors_sec_size,
        )
    )
    buf.extend(sectors_payload)

    table_payload = bytearray(24 + len(raw_offsets) * 4 + 4)
    struct.pack_into("<IIQ", table_payload, 0, len(raw_offsets), 0, base_off)
    for i, (rel_off, is_comp) in enumerate(raw_offsets):
        val = rel_off | (EWF_COMPRESSED_FLAG if is_comp else 0)
        struct.pack_into("<I", table_payload, 24 + i * 4, val)

    table_off = len(buf)
    table_sec_size = 76 + len(table_payload)
    buf.extend(_ewf_desc(b"table", table_off, table_off + table_sec_size, table_sec_size))
    buf.extend(table_payload)

    if include_table2:
        table2_off = len(buf)
        buf.extend(_ewf_desc(b"table2", table2_off, table2_off + table_sec_size, table_sec_size))
        buf.extend(table_payload)

    term_off = len(buf)
    buf.extend(_ewf_desc(terminator, term_off, term_off, 76))
    return bytes(buf)


def test_ewf_single_segment_compressed_and_uncompressed(tmp_path: Path) -> None:
    """Single-segment E01 reads compressed & uncompressed chunks across boundaries."""
    chunk_size = 2048  # 4 sectors * 512 bytes
    c0 = b"FIRST_CHUNK_" + b"\x11" * (chunk_size - 12)
    c1 = bytes((i * 7) % 256 for i in range(chunk_size))
    c2 = b"\xaa" * chunk_size
    c3 = b"LAST_CHUNK__" + b"\x44" * (chunk_size - 12)
    logical_disk = c0 + c1 + c2 + c3

    e01_bytes = _build_ewf_segment(
        seg_num=1,
        chunks_spec=[
            (c0, True, False),
            (c1, False, True),  # uncompressed with 4-byte Adler-32 trailer
            (c2, True, False),
            (c3, False, False),  # uncompressed without trailer
        ],
        volume_info=(4, 4, 512, 16),
        terminator=b"done",
        include_table2=True,
    )
    e01_path = tmp_path / "evidence.e01"
    e01_path.write_bytes(e01_bytes)

    with DiskImageReader(e01_path) as reader:
        assert reader.size_bytes == len(logical_disk)
        assert reader.logical_sector_size == 512
        assert reader.identity.sector0_hash == hashlib.sha256(logical_disk[:512]).hexdigest()

        # Cross-chunk read across chunks 0, 1, and 2
        cross = reader.read_at(1500, 3000)
        assert cross == logical_disk[1500:4500]

        # Full-image SHA-256 verification
        full = reader.read_at(0, len(logical_disk))
        assert hashlib.sha256(full).hexdigest() == hashlib.sha256(logical_disk).hexdigest()


def test_ewf_multi_segment_and_table_base_offset(tmp_path: Path) -> None:
    """Multi-segment E01 (.E01 + .E02) with table_base_offset > 0 reads seamlessly."""
    chunk_size = 1024  # 2 sectors * 512 bytes
    chunks = [bytes([0x30 + i]) * chunk_size for i in range(4)]
    logical_disk = b"".join(chunks)

    seg1 = _build_ewf_segment(
        seg_num=1,
        chunks_spec=[(chunks[0], True, False), (chunks[1], True, False)],
        volume_info=(4, 2, 512, 8),
        terminator=b"next",
        use_base_offset=False,
    )
    seg2 = _build_ewf_segment(
        seg_num=2,
        chunks_spec=[(chunks[2], True, False), (chunks[3], False, True)],
        volume_info=None,
        terminator=b"done",
        use_base_offset=True,
    )

    p1 = tmp_path / "case.E01"
    p2 = tmp_path / "case.E02"
    p1.write_bytes(seg1)
    p2.write_bytes(seg2)

    reader = DiskImageReader(p1)
    try:
        assert reader.size_bytes == len(logical_disk)
        # Cross segment boundary read (chunk 1 in .E01 -> chunk 2 in .E02)
        assert reader.read_at(1500, 1200) == logical_disk[1500:2700]
        assert (
            hashlib.sha256(reader.read_at(0, len(logical_disk))).hexdigest()
            == hashlib.sha256(logical_disk).hexdigest()
        )
    finally:
        reader.close()
    assert reader.is_closed


def test_ewf_corrupt_header_checksum_and_truncated_refused(tmp_path: Path) -> None:
    """Corrupt headers, bad Adler-32 descriptors, encrypted/bad zlib, & missing segments fail."""
    # 1. Corrupt magic on .e01 extension
    bad_magic = tmp_path / "bad_magic.e01"
    bad_magic.write_bytes(b"NOT_AN_EWF_FILE_AT_ALL")
    with pytest.raises(DeviceReadError, match="EVF magic"):
        DiskImageReader(bad_magic)

    # 2. Bad section descriptor Adler-32 checksum
    valid_seg = _build_ewf_segment(
        seg_num=1,
        chunks_spec=[(b"\x01" * 512, True, False)],
        volume_info=(1, 1, 512, 1),
        terminator=b"done",
    )
    bad_cksum = bytearray(valid_seg)
    bad_cksum[13 + 72] ^= 0xFF
    bad_cksum_path = tmp_path / "bad_cksum.e01"
    bad_cksum_path.write_bytes(bytes(bad_cksum))
    with pytest.raises(DeviceReadError, match="checksum mismatch"):
        DiskImageReader(bad_cksum_path)

    # 3. Missing continuation segment when segment 1 ends with 'next'
    missing_seg = tmp_path / "missing_seg.e01"
    missing_seg.write_bytes(
        _build_ewf_segment(
            seg_num=1,
            chunks_spec=[(b"\x02" * 512, True, False)],
            volume_info=(2, 1, 512, 2),
            terminator=b"next",
        )
    )
    with pytest.raises(DeviceReadError, match="Missing EWF continuation segment 2"):
        DiskImageReader(missing_seg)

    # 4. Corrupt/encrypted compressed chunk data fails with DeviceReadError
    c0 = b"VALID0" + b"\x00" * 506
    c1_bad = b"\xff\xfe\xfd\xfc" * 32  # invalid zlib stream
    buf = bytearray()
    buf.extend(EWF_SIGNATURE + b"\x01\x01\x00\x00\x00")
    vol = bytearray(1052)
    struct.pack_into("<IIIIQ", vol, 0, 1, 2, 1, 512, 2)
    buf.extend(_ewf_desc(b"volume", len(buf), len(buf) + 76 + 1052, 76 + 1052))
    buf.extend(vol)
    sec_off = len(buf)
    c0_z = zlib.compress(c0)
    sec_payload = c0_z + c1_bad
    buf.extend(
        _ewf_desc(b"sectors", sec_off, sec_off + 76 + len(sec_payload), 76 + len(sec_payload))
    )
    buf.extend(sec_payload)
    tbl_payload = bytearray(24 + 8)
    struct.pack_into("<IIQ", tbl_payload, 0, 2, 0, 0)
    struct.pack_into(
        "<II",
        tbl_payload,
        24,
        (sec_off + 76) | EWF_COMPRESSED_FLAG,
        (sec_off + 76 + len(c0_z)) | EWF_COMPRESSED_FLAG,
    )
    tbl_off = len(buf)
    buf.extend(_ewf_desc(b"table", tbl_off, tbl_off + 76 + len(tbl_payload), 76 + len(tbl_payload)))
    buf.extend(tbl_payload)
    done_off = len(buf)
    buf.extend(_ewf_desc(b"done", done_off, done_off, 76))

    bad_chunk_path = tmp_path / "bad_chunk.e01"
    bad_chunk_path.write_bytes(bytes(buf))
    with (
        DiskImageReader(bad_chunk_path) as reader,
        pytest.raises(DeviceReadError, match="zlib error"),
    ):
        reader.read_at(512, 512)


def test_disk_image_reader_thread_safe_concurrent_reads(tmp_path: Path) -> None:
    """Concurrent read_at calls are serialized safely by _io_lock."""
    img_path = tmp_path / "concurrent.img"
    data = bytes(i % 251 for i in range(64 * 1024))
    img_path.write_bytes(data)

    errors: list[Exception] = []
    with DiskImageReader(img_path) as reader:

        def _worker(start: int, length: int) -> None:
            try:
                for _ in range(50):
                    got = reader.read_at(start, length)
                    assert got == data[start : start + length]
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i * 1024, 512)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert not errors
