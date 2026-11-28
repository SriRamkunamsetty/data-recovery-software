"""Unit tests for second-set validators: MP4/MOV, HEIC, GIF, BMP, WAV/AVI, MP3, RAW, SQLite."""

import hashlib
import struct
import zlib
from pathlib import Path

from recoverx.carving.registry import SignatureRegistry
from recoverx.carving.scanner import CarvingScanner
from recoverx.carving.validators.bmp import BmpValidator
from recoverx.carving.validators.gif import GifValidator
from recoverx.carving.validators.isobmff import IsoBmffValidator
from recoverx.carving.validators.mp3 import Mp3Validator
from recoverx.carving.validators.riff import RiffValidator
from recoverx.carving.validators.sevenzip import SevenZipValidator
from recoverx.carving.validators.sqlite import SqliteValidator
from recoverx.carving.validators.tiff_raw import TiffRawValidator
from recoverx.carving.validators.zip_ooxml import ZipValidator
from recoverx.domain.enums import CandidateStatus
from recoverx.infrastructure.storage.fixtures import SyntheticImageBuilder
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.memory import MemoryBlockDevice

# ---------------------------------------------------------------------------
# Synthetic test builders for second-set file formats
# ---------------------------------------------------------------------------


def create_minimal_mp4(brand: bytes = b"isom") -> bytes:
    """Build a minimal valid MP4 file container (ftyp + moov + mdat)."""
    # ftyp box (16 bytes)
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", brand, 0x00000200)
    # moov box (24 bytes)
    moov_payload = b"\x00" * 16
    moov = struct.pack(">I4s", len(moov_payload) + 8, b"moov") + moov_payload
    # mdat box (32 bytes)
    mdat_payload = b"MEDIA_DATA_STREAM_TEST_CONTENT_!"
    mdat = struct.pack(">I4s", len(mdat_payload) + 8, b"mdat") + mdat_payload
    return ftyp + moov + mdat


def create_minimal_heic() -> bytes:
    """Build a minimal valid HEIC container (ftyp with heic brand + meta + mdat)."""
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", b"heic", 0)
    meta_payload = b"\x00" * 16
    meta = struct.pack(">I4s", len(meta_payload) + 8, b"meta") + meta_payload
    mdat_payload = b"IMAGE_ITEM_DATA_0123456789ABCDEF"
    mdat = struct.pack(">I4s", len(mdat_payload) + 8, b"mdat") + mdat_payload
    return ftyp + meta + mdat


def create_minimal_gif(version: bytes = b"GIF89a", width: int = 10, height: int = 10) -> bytes:
    """Build a minimal valid GIF stream terminating with 0x3B."""
    # Header: 6 bytes version + 7 bytes screen descriptor
    # Packed byte: 0x80 (Global Color Table present, 2 colors)
    hdr = version + struct.pack("<HHBBB", width, height, 0x80, 0, 0)
    # Global Color Table: 2 colors * 3 bytes = 6 bytes (Black, White)
    gct = b"\x00\x00\x00\xff\xff\xff"
    # Image Descriptor: 0x2C + 9 bytes
    img_desc = b"\x2c" + struct.pack("<HHHHB", 0, 0, width, height, 0)
    # LZW code size + data sub-blocks + terminator
    lzw_data = b"\x02\x02\x44\x01\x00"  # LZW min size 2, sub-block of 2 bytes, 0 terminator
    # Trailer: 0x3B
    trailer = b"\x3b"
    return hdr + gct + img_desc + lzw_data + trailer


def create_minimal_bmp(width: int = 4, height: int = 4) -> bytes:
    """Build a minimal valid uncompressed 24-bit BMP image."""
    row_size = ((width * 24 + 31) // 32) * 4  # 4 * 3 = 12 bytes -> aligned to 12
    image_size = row_size * height  # 12 * 4 = 48 bytes
    bf_off_bits = 54  # 14 + 40
    bf_size = bf_off_bits + image_size

    # BITMAPFILEHEADER (14 bytes)
    file_hdr = struct.pack("<2sIHHI", b"BM", bf_size, 0, 0, bf_off_bits)
    # BITMAPINFOHEADER (40 bytes)
    info_hdr = struct.pack(
        "<iiiHHIIiiII", 40, width, height, 1, 24, 0, image_size, 2835, 2835, 0, 0
    )
    pixel_data = b"\xff\x00\x00" * width  # Blue row
    padded_row = pixel_data + b"\x00" * (row_size - len(pixel_data))
    return file_hdr + info_hdr + (padded_row * height)


def create_minimal_wav(sample_rate: int = 44100, channels: int = 2) -> bytes:
    """Build a minimal valid WAV audio file container."""
    audio_data = b"\x00\x10\x00\x20" * 32  # 128 bytes of PCM data
    fmt_chunk = struct.pack(
        "<4sIHHIIHH",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        sample_rate * channels * 2,
        channels * 2,
        16,
    )
    data_chunk = struct.pack("<4sI", b"data", len(audio_data)) + audio_data
    riff_payload = b"WAVE" + fmt_chunk + data_chunk
    riff_hdr = struct.pack("<4sI", b"RIFF", len(riff_payload)) + riff_payload
    return riff_hdr


def create_minimal_avi(width: int = 320, height: int = 240) -> bytes:
    """Build a minimal valid AVI video container."""
    avih_chunk = struct.pack(
        "<4sIIIIIIIIIII", b"avih", 40, 33333, 10000, 0, 0, 100, 0, 1, 1024, width, height
    )
    list_chunk = struct.pack("<4sI4s", b"LIST", len(avih_chunk) + 4, b"hdrl") + avih_chunk
    riff_payload = b"AVI " + list_chunk
    return struct.pack("<4sI", b"RIFF", len(riff_payload)) + riff_payload


def create_minimal_mp3(num_frames: int = 8) -> bytes:
    """Build an MP3 byte stream with an ID3v2 tag and MPEG Layer III frames."""
    # ID3v2 tag: 10 bytes header + 10 bytes payload
    id3_payload = b"TIT2\x00\x00\x00\x04\x00\x00Song"
    id3_hdr = struct.pack(">3sBBB4B", b"ID3", 3, 0, 0, 0, 0, 0, len(id3_payload))
    id3_tag = id3_hdr + id3_payload

    # Single MPEG1 Layer III frame: 128 kbps, 44100 Hz -> 417 bytes
    # Frame header: 0xFF, 0xFB (MPEG1, Layer III), 0x90 (128 kbps, 44.1 kHz), 0x00
    frame_hdr = b"\xff\xfb\x90\x00"
    frame_body = b"\x55" * (417 - len(frame_hdr))
    frame = frame_hdr + frame_body
    return id3_tag + (frame * num_frames)


def create_minimal_tiff(width: int = 8, height: int = 8) -> bytes:
    """Build a minimal valid little-endian TIFF file."""
    # Header: II, magic 42, first IFD offset 8
    hdr = struct.pack("<2sHI", b"II", 42, 8)
    strip_data = b"\xaa" * (width * height)
    strip_offset = (
        8 + 2 + (4 * 12) + 4
    )  # Header (8) + num_entries (2) + 4 entries (48) + next_ifd (4) = 62

    # IFD0 with 4 tags: ImageWidth, ImageLength, StripOffsets, StripByteCounts
    entries = (
        struct.pack("<HHI4s", 0x0100, 4, 1, struct.pack("<I", width))
        + struct.pack("<HHI4s", 0x0101, 4, 1, struct.pack("<I", height))
        + struct.pack("<HHI4s", 0x0111, 4, 1, struct.pack("<I", strip_offset))
        + struct.pack("<HHI4s", 0x0117, 4, 1, struct.pack("<I", len(strip_data)))
    )
    ifd0 = struct.pack("<H", 4) + entries + struct.pack("<I", 0)
    return hdr + ifd0 + strip_data


def create_minimal_sqlite(page_size: int = 4096, page_count: int = 3) -> bytes:
    """Build a minimal valid SQLite 3 database header and B-tree page 1."""
    hdr = bytearray(100)
    hdr[:16] = b"SQLite format 3\x00"
    struct.pack_into(">H", hdr, 16, page_size)
    struct.pack_into(">I", hdr, 28, page_count)
    struct.pack_into(">I", hdr, 56, 1)  # UTF-8 encoding

    # B-tree page 1 header: leaf table (0x0D) at offset 100
    btree_hdr = b"\x0d\x00\x00\x00\x00\x00\x00\x00"
    page1 = bytes(hdr) + btree_hdr + b"\x00" * (page_size - 108)
    pages = [page1] + [b"\x55" * page_size for _ in range(page_count - 1)]
    return b"".join(pages)


# ---------------------------------------------------------------------------
# Validator Unit Tests
# ---------------------------------------------------------------------------


def test_isobmff_validator_mp4_complete(tmp_path: Path) -> None:
    """Test IsoBmffValidator validates complete MP4 container with ftyp, moov, mdat."""
    mp4_bytes = create_minimal_mp4()
    builder = SyntheticImageBuilder(total_size_bytes=len(mp4_bytes) + 1024)
    builder.add_raw(mp4_bytes, offset=512)
    manifest = builder.build(tmp_path / "test_mp4.raw")

    validator = IsoBmffValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=512)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "mp4"
        assert res.size_bytes == len(mp4_bytes)


def test_isobmff_validator_heic(tmp_path: Path) -> None:
    """Test IsoBmffValidator recognizes HEIC brand and sets extension."""
    heic_bytes = create_minimal_heic()
    builder = SyntheticImageBuilder(total_size_bytes=len(heic_bytes) + 1024)
    builder.add_raw(heic_bytes, offset=256)
    manifest = builder.build(tmp_path / "test_heic.raw")

    validator = IsoBmffValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=256)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "heic"
        assert res.size_bytes == len(heic_bytes)


def test_isobmff_validator_truncated(tmp_path: Path) -> None:
    """Test IsoBmffValidator reports TRUNCATED when box size extends past end of device."""
    mp4_bytes = create_minimal_mp4()
    truncated_bytes = mp4_bytes[:24]  # Truncated inside moov box
    builder = SyntheticImageBuilder(total_size_bytes=len(truncated_bytes) + 128)
    builder.add_raw(truncated_bytes, offset=64)
    manifest = builder.build(tmp_path / "test_mp4_trunc.raw")

    validator = IsoBmffValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=64)
        assert res.status == CandidateStatus.TRUNCATED


def test_gif_validator_valid_gif89a(tmp_path: Path) -> None:
    """Test GifValidator successfully walks GIF89a to trailer 0x3B."""
    gif_bytes = create_minimal_gif(version=b"GIF89a", width=32, height=32)
    builder = SyntheticImageBuilder(total_size_bytes=len(gif_bytes) + 512)
    builder.add_raw(gif_bytes, offset=128)
    manifest = builder.build(tmp_path / "test_gif.raw")

    validator = GifValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=128)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "gif"
        assert res.size_bytes == len(gif_bytes)


def test_gif_validator_truncated(tmp_path: Path) -> None:
    """Test GifValidator marks file TRUNCATED if trailer 0x3B is missing."""
    gif_bytes = create_minimal_gif()[:-1]  # Strip trailer 0x3B
    builder = SyntheticImageBuilder(total_size_bytes=len(gif_bytes) + 512)
    builder.add_raw(gif_bytes, offset=128)
    manifest = builder.build(tmp_path / "test_gif_trunc.raw")

    validator = GifValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=128)
        assert res.status == CandidateStatus.TRUNCATED


def test_bmp_validator_valid(tmp_path: Path) -> None:
    """Test BmpValidator verifies row alignment and full image size."""
    bmp_bytes = create_minimal_bmp(width=8, height=8)
    builder = SyntheticImageBuilder(total_size_bytes=len(bmp_bytes) + 1024)
    builder.add_raw(bmp_bytes, offset=256)
    manifest = builder.build(tmp_path / "test_bmp.raw")

    validator = BmpValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=256)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "bmp"
        assert res.size_bytes == len(bmp_bytes)


def test_bmp_validator_truncated(tmp_path: Path) -> None:
    """Test BmpValidator marks file TRUNCATED when device ends before pixel rows."""
    bmp_bytes = create_minimal_bmp(width=8, height=8)
    short_bmp = bmp_bytes[:60]  # Only header and first partial row
    builder = SyntheticImageBuilder(total_size_bytes=len(short_bmp) + 64)
    builder.add_raw(short_bmp, offset=32)
    manifest = builder.build(tmp_path / "test_bmp_trunc.raw")

    validator = BmpValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=32)
        assert res.status == CandidateStatus.TRUNCATED


def test_riff_validator_wav(tmp_path: Path) -> None:
    """Test RiffValidator validates WAV audio structure and chunk sizes."""
    wav_bytes = create_minimal_wav()
    builder = SyntheticImageBuilder(total_size_bytes=len(wav_bytes) + 1024)
    builder.add_raw(wav_bytes, offset=512)
    manifest = builder.build(tmp_path / "test_wav.raw")

    validator = RiffValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=512)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "wav"
        assert res.size_bytes == len(wav_bytes)


def test_riff_validator_avi(tmp_path: Path) -> None:
    """Test RiffValidator validates AVI container structure."""
    avi_bytes = create_minimal_avi()
    builder = SyntheticImageBuilder(total_size_bytes=len(avi_bytes) + 1024)
    builder.add_raw(avi_bytes, offset=256)
    manifest = builder.build(tmp_path / "test_avi.raw")

    validator = RiffValidator("AVI")
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=256)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "avi"
        assert res.size_bytes == len(avi_bytes)


def test_mp3_validator_valid_chain(tmp_path: Path) -> None:
    """Test Mp3Validator walks ID3v2 tag and MPEG audio frame chain."""
    mp3_bytes = create_minimal_mp3(num_frames=8)
    builder = SyntheticImageBuilder(total_size_bytes=len(mp3_bytes) + 2048)
    builder.add_raw(mp3_bytes, offset=1024)
    manifest = builder.build(tmp_path / "test_mp3.raw")

    validator = Mp3Validator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=1024)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "mp3"
        assert res.size_bytes == len(mp3_bytes)


def test_tiff_raw_validator_valid(tmp_path: Path) -> None:
    """Test TiffRawValidator walks IFD entries and calculates file size from strip offsets."""
    tiff_bytes = create_minimal_tiff(width=16, height=16)
    builder = SyntheticImageBuilder(total_size_bytes=len(tiff_bytes) + 1024)
    builder.add_raw(tiff_bytes, offset=512)
    manifest = builder.build(tmp_path / "test_tiff.raw")

    validator = TiffRawValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=512)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "tif"
        assert res.size_bytes == len(tiff_bytes)


def test_sqlite_validator_valid(tmp_path: Path) -> None:
    """Test SqliteValidator validates page count and page size from 100-byte header."""
    sqlite_bytes = create_minimal_sqlite(page_size=4096, page_count=4)
    builder = SyntheticImageBuilder(total_size_bytes=len(sqlite_bytes) + 4096)
    builder.add_raw(sqlite_bytes, offset=2048)
    manifest = builder.build(tmp_path / "test_sqlite.raw")

    validator = SqliteValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=2048)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.extension == "sqlite"
        assert res.size_bytes == len(sqlite_bytes)


def test_sqlite_validator_truncated(tmp_path: Path) -> None:
    """Test SqliteValidator detects when total pages exceed device capacity."""
    sqlite_bytes = create_minimal_sqlite(page_size=4096, page_count=5)
    # Only write 2 pages out of 5
    partial_bytes = sqlite_bytes[: 4096 * 2]
    builder = SyntheticImageBuilder(total_size_bytes=len(partial_bytes) + 512)
    builder.add_raw(partial_bytes, offset=128)
    manifest = builder.build(tmp_path / "test_sqlite_trunc.raw")

    validator = SqliteValidator()
    with DiskImageReader(manifest.image_path) as reader:
        res = validator.validate(reader, header_offset=128)
        assert res.status == CandidateStatus.TRUNCATED


def test_sqlite_exact_100_bytes_and_oversized_max_search() -> None:
    """SQLite exact 100-byte header must not raise IndexError; oversized DB returns TRUNCATED."""
    raw = create_minimal_sqlite(page_size=4096, page_count=10)
    # Exact 100 bytes at header_offset=0
    dev_100 = MemoryBlockDevice(raw[:100])
    res_100 = SqliteValidator().validate(dev_100, header_offset=0)
    assert res_100.status == CandidateStatus.TRUNCATED
    assert res_100.size_bytes == 100

    # Declared 4096 * 10 = 40960 > max_search_bytes = 8192 -> must return TRUNCATED
    dev_full = MemoryBlockDevice(raw)
    res_capped = SqliteValidator().validate(dev_full, header_offset=0, max_search_bytes=8192)
    assert res_capped.status == CandidateStatus.TRUNCATED


def test_sevenzip_validator_and_registry() -> None:
    """SevenZipValidator validates CRCs, bounds, SHA-256, and registers new formats."""
    body = b"\xab" * 32
    next_hdr = b"\x01\x04\x06\x00\x23\x03\x01\x01"
    next_crc = zlib.crc32(next_hdr) & 0xFFFFFFFF
    start_hdr = struct.pack("<QQI", len(body), len(next_hdr), next_crc)
    start_crc = zlib.crc32(start_hdr) & 0xFFFFFFFF
    archive = (
        b"7z\xbc\xaf'\x1c" + struct.pack("<BBI", 0, 4, start_crc) + start_hdr + body + next_hdr
    )

    dev = MemoryBlockDevice(archive + b"\x00" * 512)
    res = SevenZipValidator().validate(dev, header_offset=0)
    assert res.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res.extension == "7z"
    assert res.size_bytes == len(archive)
    assert res.sha256 == hashlib.sha256(archive).hexdigest()

    # Corrupt StartHeaderCRC -> SIGNATURE_MATCHED
    bad_start = bytearray(archive)
    bad_start[8] ^= 0xFF
    res_bad_start = SevenZipValidator().validate(MemoryBlockDevice(bytes(bad_start)), 0)
    assert res_bad_start.status == CandidateStatus.SIGNATURE_MATCHED

    # Corrupt NextHeaderCRC -> TRUNCATED
    bad_next = bytearray(archive)
    bad_next[-1] ^= 0xFF
    res_bad_next = SevenZipValidator().validate(MemoryBlockDevice(bytes(bad_next)), 0)
    assert res_bad_next.status == CandidateStatus.TRUNCATED

    # Truncated archive -> TRUNCATED
    res_trunc = SevenZipValidator().validate(MemoryBlockDevice(archive[:-2]), 0)
    assert res_trunc.status == CandidateStatus.TRUNCATED

    # Registry lookups
    reg = SignatureRegistry.default_registry()
    assert isinstance(reg.get_validator_for_extension("7z"), SevenZipValidator)
    assert isinstance(reg.get_validator_for_extension("avif"), IsoBmffValidator)
    assert isinstance(reg.get_validator_for_extension("cr3"), IsoBmffValidator)
    for zip_ext in ("epub", "odt", "ods", "odp"):
        assert isinstance(reg.get_validator_for_extension(zip_ext), ZipValidator)


def test_isobmff_avif_cr3_large_ftyp_and_trailing_boxes() -> None:
    """IsoBmffValidator supports AVIF, CR3, >64B ftyp, and trailing top-level boxes."""
    # 1. AVIF with meta + idat
    ftyp_avif = struct.pack(">I4s4sI", 20, b"ftyp", b"avif", 0) + b"mif1"
    meta = struct.pack(">I4s", 16, b"meta") + b"\x00" * 8
    idat = struct.pack(">I4s", 20, b"idat") + b"AVIF_PIXELS!"
    avif = ftyp_avif + meta + idat
    res_avif = IsoBmffValidator().validate(MemoryBlockDevice(avif + b"\x00" * 64), 0)
    assert res_avif.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res_avif.extension == "avif"
    assert res_avif.size_bytes == len(avif)

    # 2. AVIS sequence with meta + mdat
    ftyp_avis = struct.pack(">I4s4sI", 16, b"ftyp", b"avis", 0)
    mdat = struct.pack(">I4s", 16, b"mdat") + b"\x11" * 8
    avis = ftyp_avis + meta + mdat
    res_avis = IsoBmffValidator().validate(MemoryBlockDevice(avis), 0)
    assert res_avis.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res_avis.extension == "avif"

    # 3. CR3 (brand b"crx ") with >64B ftyp and trailing free/meta/udta/moof/mdat
    compat = b"isom" * 16 + b"crx "  # 68 bytes of compat -> ftyp = 84 bytes (> 64 B)
    ftyp_cr3 = struct.pack(">I4s4sI", 16 + len(compat), b"ftyp", b"crx ", 0) + compat
    moov = struct.pack(">I4s", 16, b"moov") + b"\x00" * 8
    free_box = struct.pack(">I4s", 12, b"free") + b"\x00" * 4
    udta_box = struct.pack(">I4s", 12, b"udta") + b"\x00" * 4
    moof_box = struct.pack(">I4s", 16, b"moof") + b"\x00" * 8
    cr3 = ftyp_cr3 + moov + mdat + free_box + meta + udta_box + moof_box + mdat
    res_cr3 = IsoBmffValidator().validate(MemoryBlockDevice(cr3 + b"\x00" * 128), 0)
    assert res_cr3.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res_cr3.extension == "cr3"
    assert res_cr3.size_bytes == len(cr3)


def test_tiff_raw_large_strips_short_type_subifd_jpeg_and_dng() -> None:
    """TiffRawValidator handles >256 strips, SHORT arrays, SubIFDs, JPEGInterchange, and DNG."""
    # Build TIFF with 300 SHORT strips (> 1024B array? 300*4 LONG = 1200B), plus SubIFD & DNGVersion
    n_strips = 300
    hdr = struct.pack("<2sHI", b"II", 42, 8)
    # IFD0: 5 entries -> size = 2 + 5*12 + 4 = 66, starts at 8 -> ends at 74
    # Place DNGVersion (4 bytes inline), Make ("Canon\x00"), SubIFDs (1 LONG -> sub_ifd),
    # StripOffsets (300 LONGs), StripByteCounts (300 LONGs)
    make_off = 74
    make_bytes = b"Canon\x00"
    offs_array_off = make_off + len(make_bytes)
    cnts_array_off = offs_array_off + n_strips * 4
    subifd_off = cnts_array_off + n_strips * 4
    # SubIFD has 4 entries (SHORT StripOffsets inline 2 strips + StripByteCounts + JPEGInterchange)
    subifd_size = 2 + 4 * 12 + 4
    strip_data_start = subifd_off + subifd_size
    # Each strip in IFD0 is 4 bytes -> 300 * 4 = 1200 bytes
    strip_offsets = [strip_data_start + i * 4 for i in range(n_strips)]
    strip_counts = [4] * n_strips
    # SubIFD JPEGInterchange placed AFTER strip data
    jpeg_off = strip_data_start + n_strips * 4
    jpeg_len = 256
    total_expected = jpeg_off + jpeg_len

    ifd0_entries = (
        struct.pack("<HHI4s", 0x010F, 2, len(make_bytes), struct.pack("<I", make_off))
        + struct.pack("<HHI4s", 0xC612, 1, 4, b"\x01\x04\x00\x00")  # DNGVersion
        + struct.pack("<HHI4s", 0x014A, 13, 1, struct.pack("<I", subifd_off))  # SubIFDs
        + struct.pack("<HHI4s", 0x0111, 4, n_strips, struct.pack("<I", offs_array_off))
        + struct.pack("<HHI4s", 0x0117, 4, n_strips, struct.pack("<I", cnts_array_off))
    )
    ifd0 = struct.pack("<H", 5) + ifd0_entries + struct.pack("<I", 0)

    # SubIFD with SHORT inline StripOffsets/Counts + JPEGInterchangeFormat
    sub_entries = (
        struct.pack(
            "<HHI4s", 0x0111, 3, 2, struct.pack("<HH", strip_data_start, strip_data_start + 8)
        )
        + struct.pack("<HHI4s", 0x0117, 3, 2, struct.pack("<HH", 4, 4))
        + struct.pack("<HHI4s", 0x0201, 4, 1, struct.pack("<I", jpeg_off))
        + struct.pack("<HHI4s", 0x0202, 4, 1, struct.pack("<I", jpeg_len))
    )
    sub_ifd = struct.pack("<H", 4) + sub_entries + struct.pack("<I", 0)

    blob = bytearray(total_expected + 512)
    blob[0:8] = hdr
    blob[8:74] = ifd0
    blob[make_off : make_off + len(make_bytes)] = make_bytes
    blob[offs_array_off:cnts_array_off] = struct.pack(f"<{n_strips}I", *strip_offsets)
    blob[cnts_array_off:subifd_off] = struct.pack(f"<{n_strips}I", *strip_counts)
    blob[subifd_off:strip_data_start] = sub_ifd

    res = TiffRawValidator().validate(MemoryBlockDevice(bytes(blob)), header_offset=0)
    assert res.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res.extension == "dng"  # DNGVersion overrides Canon Make
    assert res.size_bytes == total_expected


def test_mp3_headerless_layer3_and_id3_padding() -> None:
    """Mp3Validator supports headerless MPEG Layer III, null padding after ID3, and scanner."""
    # MPEG1 Layer III (0xFF 0xFB), 128 kbps 44.1kHz -> 417 bytes/frame
    raw_frame = b"\xff\xfb\x90\x00" + b"\x55" * (417 - 4)
    raw_mp3 = raw_frame * 6
    res_raw = Mp3Validator().validate(MemoryBlockDevice(raw_mp3 + b"\x00" * 256), 0)
    assert res_raw.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res_raw.extension == "mp3"
    assert res_raw.size_bytes == len(raw_mp3)

    # MPEG2 Layer III (0xFF 0xF3): 64 kbps (idx=8), 22050 Hz (idx=0) -> 72*64000//22050 = 208 B
    mpeg2_frame = b"\xff\xf3\x80\x00" + b"\x33" * (208 - 4)
    mpeg2_mp3 = mpeg2_frame * 6
    res_m2 = Mp3Validator().validate(MemoryBlockDevice(mpeg2_mp3), 0)
    assert res_m2.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res_m2.size_bytes == len(mpeg2_mp3)

    # Layer II (0xFF 0xFD -> layer_bits=2) must NOT validate as MP3
    layer2_frame = b"\xff\xfd\x90\x00" + b"\x55" * (417 - 4)
    res_l2 = Mp3Validator().validate(MemoryBlockDevice(layer2_frame * 6), 0)
    assert res_l2.status == CandidateStatus.SIGNATURE_MATCHED

    # ID3v2 followed by 64 bytes of null padding
    id3_payload = b"TIT2\x00\x00\x00\x04\x00\x00Song"
    id3_hdr = struct.pack(">3sBBB4B", b"ID3", 3, 0, 0, 0, 0, 0, len(id3_payload))
    padded_mp3 = id3_hdr + id3_payload + (b"\x00" * 64) + raw_mp3
    res_pad = Mp3Validator().validate(MemoryBlockDevice(padded_mp3), 0)
    assert res_pad.status == CandidateStatus.STRUCTURE_VALIDATED
    assert res_pad.size_bytes == len(padded_mp3)

    # CarvingScanner discovers raw headerless MP3 cleanly as 1 candidate
    disk = (b"\x00" * 2048) + raw_mp3 + (b"\x00" * 2048)
    cands = CarvingScanner().scan(MemoryBlockDevice(disk))
    mp3_cands = [c for c in cands if c.extension == "mp3"]
    assert len(mp3_cands) == 1
    assert mp3_cands[0].source_offset == 2048
    assert mp3_cands[0].status == CandidateStatus.STRUCTURE_VALIDATED
    assert mp3_cands[0].size_bytes == len(raw_mp3)


def test_riff_corrupt_chunk_early_break_is_truncated() -> None:
    """RiffValidator returns TRUNCATED when chunk loop breaks before declared RIFF end."""
    wav = bytearray(create_minimal_wav())
    # Corrupt the 'data' chunk id into non-ASCII bytes mid-stream while total_file_size still fits
    data_idx = wav.index(b"data")
    wav[data_idx : data_idx + 4] = b"\xff\x00\xfe\x01"
    dev = MemoryBlockDevice(bytes(wav) + b"\x00" * 512)
    res = RiffValidator().validate(dev, 0)
    assert res.status == CandidateStatus.TRUNCATED
