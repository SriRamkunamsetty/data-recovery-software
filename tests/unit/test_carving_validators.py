"""Unit tests for individual format validators."""

import hashlib
import io
import struct
import zipfile
from pathlib import Path

from recoverx.carving.validators.jpeg import JpegValidator
from recoverx.carving.validators.pdf import PdfValidator
from recoverx.carving.validators.png import PngValidator
from recoverx.carving.validators.zip_ooxml import ZipValidator
from recoverx.domain.enums import CandidateStatus
from recoverx.infrastructure.storage.fixtures import SyntheticImageBuilder
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from tests.fixtures.sample_files import (
    create_jpeg_with_exif_thumbnail,
    create_minimal_docx,
    create_minimal_jpeg,
    create_minimal_pdf,
    create_minimal_png,
    create_minimal_zip,
)


class TestJpegValidator:
    """Validate JpegValidator behavior on complete, corrupt, and embedded thumbnail images."""

    def test_valid_minimal_jpeg(self, tmp_path: Path) -> None:
        jpeg_bytes = create_minimal_jpeg()
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("valid.jpg", jpeg_bytes, offset=1024)
        manifest = builder.build(tmp_path / "jpeg_test.img")

        validator = JpegValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=1024)

            assert result.status == CandidateStatus.STRUCTURE_VALIDATED
            assert result.size_bytes == len(jpeg_bytes)
            assert result.extension == "jpg"
            assert result.sha256 is not None

    def test_jpeg_with_embedded_exif_thumbnail(self, tmp_path: Path) -> None:
        jpeg_bytes = create_jpeg_with_exif_thumbnail()
        builder = SyntheticImageBuilder(total_size_bytes=128 * 1024)
        builder.add_file("thumb.jpg", jpeg_bytes, offset=2048)
        manifest = builder.build(tmp_path / "exif_test.img")

        validator = JpegValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=2048)

            assert result.status == CandidateStatus.STRUCTURE_VALIDATED
            assert result.size_bytes == len(jpeg_bytes)
            # Embedded thumbnail range must be captured for carving scanner deduplication
            assert len(result.inner_ranges_to_skip) > 0

    def test_truncated_jpeg_missing_eoi(self, tmp_path: Path) -> None:
        # Cut off before EOI marker
        jpeg_bytes = create_minimal_jpeg()[:-10]
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("truncated.jpg", jpeg_bytes, offset=512)
        manifest = builder.build(tmp_path / "trunc_test.img")

        validator = JpegValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=512)
            assert result.status == CandidateStatus.TRUNCATED

    def test_progressive_multiscan_jpeg(self) -> None:
        """Progressive/multi-scan JPEG with post-SOS DHT/DQT/DRI/APPn/COM/SOS reaches EOI."""
        buf = bytearray()
        buf.extend(b"\xff\xd8")  # SOI
        # SOF2 (Progressive DCT)
        buf.extend(b"\xff\xc2" + struct.pack(">H", 11) + b"\x08\x00\x01\x00\x01\x01\x01\x11\x00")
        # Scan 1 SOS + entropy
        buf.extend(b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00")
        buf.extend(b"\x11\x22\xff\x00\x33")
        # Inter-scan DHT, DQT, DRI, APP2, COM before Scan 2
        buf.extend(b"\xff\xc4" + struct.pack(">H", 6) + b"\x00\x00\x00\x00")
        buf.extend(b"\xff\xdb" + struct.pack(">H", 6) + b"\x00\x10\x10\x10")
        buf.extend(b"\xff\xdd" + struct.pack(">H", 4) + struct.pack(">H", 8))
        buf.extend(b"\xff\xe2" + struct.pack(">H", 6) + b"ICC\x00")
        buf.extend(b"\xff\xfe" + struct.pack(">H", 6) + b"note")
        # Scan 2 SOS + entropy + fill FF + EOI
        buf.extend(b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00")
        buf.extend(b"\x44\x55\xff\xd0\x66\xff\xff\xd9")

        jpeg_bytes = bytes(buf)
        dev = MemoryBlockDevice(jpeg_bytes + b"\x00" * 512)
        res = JpegValidator().validate(dev, header_offset=0)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.size_bytes == len(jpeg_bytes)
        assert res.sha256 == hashlib.sha256(jpeg_bytes).hexdigest()

    def test_trailing_0xff_at_max_len_does_not_hang(self) -> None:
        """Trailing 0xFF at max_len - 1 in _scan_entropy_data terminates immediately."""
        payload = (
            b"\xff\xd8"
            + b"\xff\xc0"
            + struct.pack(">H", 11)
            + b"\x08\x00\x01\x00\x01\x01\x01\x11\x00"
            + b"\xff\xda"
            + struct.pack(">H", 8)
            + b"\x01\x01\x00\x00\x3f\x00"
            + b"\x12\x34\xff"
        )
        dev = MemoryBlockDevice(payload)
        res = JpegValidator().validate(dev, header_offset=0, max_search_bytes=len(payload))
        assert res.status == CandidateStatus.TRUNCATED
        assert res.size_bytes == len(payload)


class TestPngValidator:
    """Validate PngValidator behavior on clean, CRC-corrupted, and truncated streams."""

    def test_valid_png(self, tmp_path: Path) -> None:
        png_bytes = create_minimal_png()
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("valid.png", png_bytes, offset=512)
        manifest = builder.build(tmp_path / "png_test.img")

        validator = PngValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=512)
            assert result.status == CandidateStatus.STRUCTURE_VALIDATED
            assert result.size_bytes == len(png_bytes)
            assert result.extension == "png"

    def test_png_corrupt_crc(self, tmp_path: Path) -> None:
        png_bytes = bytearray(create_minimal_png())
        # Corrupt 1 byte in the IHDR data section
        png_bytes[16] ^= 0xFF
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("corrupt.png", bytes(png_bytes), offset=512)
        manifest = builder.build(tmp_path / "png_crc.img")

        validator = PngValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=512)
            assert result.status == CandidateStatus.TRUNCATED
            assert "CRC mismatch" in result.notes

    def test_png_truncated_before_iend(self, tmp_path: Path) -> None:
        png_bytes = create_minimal_png()[:-12]  # Strip IEND chunk
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("no_iend.png", png_bytes, offset=512)
        manifest = builder.build(tmp_path / "png_no_iend.img")

        validator = PngValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=512)
            assert result.status == CandidateStatus.TRUNCATED


class TestPdfValidator:
    """Validate PdfValidator behavior."""

    def test_valid_pdf(self, tmp_path: Path) -> None:
        pdf_bytes = create_minimal_pdf()
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("doc.pdf", pdf_bytes, offset=1024)
        manifest = builder.build(tmp_path / "pdf_test.img")

        validator = PdfValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=1024)
            assert result.status == CandidateStatus.STRUCTURE_VALIDATED
            assert result.extension == "pdf"

    def test_truncated_pdf_missing_eof(self, tmp_path: Path) -> None:
        pdf_bytes = create_minimal_pdf()[:80]  # Cut before xref and %%EOF
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("cut.pdf", pdf_bytes, offset=1024)
        manifest = builder.build(tmp_path / "pdf_cut.img")

        validator = PdfValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=1024)
            assert result.status == CandidateStatus.TRUNCATED

    def test_two_distinct_pdfs_not_swallowed(self) -> None:
        """Validating first PDF stops cleanly instead of swallowing a second PDF in window."""
        pdf1 = create_minimal_pdf()
        pdf2 = create_minimal_pdf()
        image = pdf1 + (b"\x00" * 4096) + pdf2
        dev = MemoryBlockDevice(image)

        res1 = PdfValidator().validate(dev, header_offset=0)
        assert res1.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res1.size_bytes == len(pdf1)
        assert res1.sha256 == hashlib.sha256(pdf1).hexdigest()

        # Also verify back-to-back PDFs with zero gap
        dev_adj = MemoryBlockDevice(pdf1 + pdf2)
        res_adj = PdfValidator().validate(dev_adj, header_offset=0)
        assert res_adj.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res_adj.size_bytes == len(pdf1)

        # Truncated PDF1 immediately before PDF2 must not claim PDF2's %%EOF
        trunc_pdf1 = pdf1[:50]
        dev_trunc = MemoryBlockDevice(trunc_pdf1 + pdf2)
        res_trunc = PdfValidator().validate(dev_trunc, header_offset=0)
        assert res_trunc.status == CandidateStatus.TRUNCATED
        assert res_trunc.size_bytes == len(trunc_pdf1)

    def test_pdf_incremental_update_included(self) -> None:
        """Incremental update with /Prev, xref, and second %%EOF is included in size."""
        base_pdf = create_minimal_pdf()
        update = (
            b"3 0 obj\n<< /Info (updated) >>\nendobj\n"
            b"xref\n3 1\n0000000250 00000 n \n"
            b"trailer\n<< /Size 4 /Prev 115 /Root 1 0 R >>\n"
            b"startxref\n290\n%%EOF\n"
        )
        full_pdf = base_pdf + update
        dev = MemoryBlockDevice(full_pdf + b"\x00" * 1024)
        res = PdfValidator().validate(dev, header_offset=0)
        assert res.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res.size_bytes == len(full_pdf)


class TestZipAndOfficeValidator:
    """Validate ZipValidator behavior for standard archives and OOXML classification."""

    def test_valid_zip(self, tmp_path: Path) -> None:
        zip_bytes = create_minimal_zip()
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("archive.zip", zip_bytes, offset=2048)
        manifest = builder.build(tmp_path / "zip_test.img")

        validator = ZipValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=2048)
            assert result.status == CandidateStatus.STRUCTURE_VALIDATED
            assert result.extension == "zip"

    def test_valid_docx_classification(self, tmp_path: Path) -> None:
        docx_bytes = create_minimal_docx()
        builder = SyntheticImageBuilder(total_size_bytes=128 * 1024)
        builder.add_file("document.docx", docx_bytes, offset=4096)
        manifest = builder.build(tmp_path / "docx_test.img")

        validator = ZipValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=4096)
            assert result.status == CandidateStatus.STRUCTURE_VALIDATED
            assert result.extension == "docx"

    def test_truncated_zip_missing_eocd(self, tmp_path: Path) -> None:
        zip_bytes = create_minimal_zip()[:60]  # Strip Central Directory and EOCD
        builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
        builder.add_file("broken.zip", zip_bytes, offset=1024)
        manifest = builder.build(tmp_path / "zip_broken.img")

        validator = ZipValidator()
        with DiskImageReader(manifest.image_path) as reader:
            result = validator.validate(reader, header_offset=1024)
            assert result.status == CandidateStatus.TRUNCATED

    def test_opendocument_epub_vsdx_xps_classification(self) -> None:
        """ODT/ODS/ODP, EPUB, VSDX, and XPS are classified distinctly without forcing DOCX."""
        cases = [
            (
                "odt",
                [
                    ("mimetype", "application/vnd.oasis.opendocument.text", zipfile.ZIP_STORED),
                    ("content.xml", "<office:document-content/>", zipfile.ZIP_DEFLATED),
                ],
            ),
            (
                "ods",
                [
                    (
                        "mimetype",
                        "application/vnd.oasis.opendocument.spreadsheet",
                        zipfile.ZIP_STORED,
                    ),
                    ("content.xml", "<office:document-content/>", zipfile.ZIP_DEFLATED),
                ],
            ),
            (
                "odp",
                [
                    (
                        "mimetype",
                        "application/vnd.oasis.opendocument.presentation",
                        zipfile.ZIP_STORED,
                    ),
                    ("content.xml", "<office:document-content/>", zipfile.ZIP_DEFLATED),
                ],
            ),
            (
                "epub",
                [
                    ("mimetype", "application/epub+zip", zipfile.ZIP_STORED),
                    ("META-INF/container.xml", "<container/>", zipfile.ZIP_DEFLATED),
                ],
            ),
            (
                "vsdx",
                [
                    ("[Content_Types].xml", "<Types/>", zipfile.ZIP_DEFLATED),
                    ("visio/document.xml", "<VisioDocument/>", zipfile.ZIP_DEFLATED),
                ],
            ),
            (
                "xps",
                [
                    ("[Content_Types].xml", "<Types/>", zipfile.ZIP_DEFLATED),
                    (
                        "FixedDocumentSequence.fdseq",
                        "<FixedDocumentSequence/>",
                        zipfile.ZIP_DEFLATED,
                    ),
                ],
            ),
        ]
        for expected_ext, entries in cases:
            bio = io.BytesIO()
            with zipfile.ZipFile(bio, "w") as zf:
                for name, body, comp in entries:
                    zf.writestr(name, body, compress_type=comp)
            raw = bio.getvalue()
            dev = MemoryBlockDevice(raw + b"\x00" * 512)
            res = ZipValidator().validate(dev, header_offset=0)
            assert res.status == CandidateStatus.STRUCTURE_VALIDATED
            assert res.extension == expected_ext
            assert res.size_bytes == len(raw)

    def test_truncated_zip_does_not_attach_to_later_eocd(self) -> None:
        """Truncated ZIP must not attach to an unrelated later PK\\x05\\x06 across empty sectors."""
        zip1_trunc = create_minimal_zip()[:40]
        zip2 = create_minimal_zip()
        image = zip1_trunc + (b"\x00" * 8192) + zip2
        dev = MemoryBlockDevice(image)

        res1 = ZipValidator().validate(dev, header_offset=0)
        assert res1.status == CandidateStatus.TRUNCATED

        # Validating zip1 when both zip1 and zip2 exist returns exact zip1 size
        zip1 = create_minimal_zip()
        dev_both = MemoryBlockDevice(zip1 + (b"\x00" * 4096) + zip2)
        res_both = ZipValidator().validate(dev_both, header_offset=0)
        assert res_both.status == CandidateStatus.STRUCTURE_VALIDATED
        assert res_both.size_bytes == len(zip1)
