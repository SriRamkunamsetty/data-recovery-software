"""Unit tests for sandboxed preview subprocess execution, limits, and safety."""

import io
import sqlite3
import struct
import zipfile
from pathlib import Path

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from recoverx.config import AppConfig
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.presentation.demo import _create_minimal_jpeg
from recoverx.presentation.dialogs.preview_dialog import (
    MAX_PREVIEW_BYTES,
    FilePreviewDialog,
)
from recoverx.presentation.preview import worker as preview_worker
from recoverx.presentation.preview.sandbox import (
    DEFAULT_PREVIEW_TIMEOUT_SECONDS,
    MAX_PREVIEW_INPUT_BYTES,
    PreviewSandbox,
)


@pytest.fixture
def sandbox() -> PreviewSandbox:
    return PreviewSandbox(default_timeout_sec=5.0)


def test_preview_sandbox_empty_input(sandbox: PreviewSandbox) -> None:
    """Test preview sandbox gracefully rejects 0-byte input."""
    res = sandbox.generate_preview(b"", "txt")
    assert res.success is False
    assert res.preview_type == "error"
    assert "Empty" in res.error


def test_preview_sandbox_text(sandbox: PreviewSandbox) -> None:
    """Test preview sandbox extracts and sanitizes text content."""
    text_data = b"Hello RecoverX Forensic Recovery!\nLine 2\tIndented"
    res = sandbox.generate_preview(text_data, "txt")
    assert res.success is True
    assert res.preview_type == "text"
    assert "Hello RecoverX" in res.content
    assert res.metadata.get("lines_count") == 2


def test_preview_sandbox_image_jpeg(sandbox: PreviewSandbox) -> None:
    """Test preview sandbox decodes JPEG and returns base64 PNG."""
    jpeg_data = _create_minimal_jpeg()
    res = sandbox.generate_preview(jpeg_data, "jpg")
    assert res.success is True
    assert res.preview_type == "image"
    assert res.metadata.get("width") == 1
    assert res.metadata.get("height") == 1
    assert len(res.image_b64) > 0


def test_preview_sandbox_audio_wav(sandbox: PreviewSandbox) -> None:
    """Test preview sandbox extracts WAV metadata without playback."""
    audio_data = b"\x00\x10" * 32
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 2, 44100, 44100 * 4, 4, 16)
    data_chunk = struct.pack("<4sI", b"data", len(audio_data)) + audio_data
    riff_payload = b"WAVE" + fmt_chunk + data_chunk
    wav_bytes = struct.pack("<4sI", b"RIFF", len(riff_payload)) + riff_payload

    res = sandbox.generate_preview(wav_bytes, "wav")
    assert res.success is True
    assert res.preview_type == "audio"
    assert "44,100" in res.metadata.get("sample_rate", "")
    assert "Stereo" in res.metadata.get("channels", "")


def test_preview_sandbox_sqlite(sandbox: PreviewSandbox) -> None:
    """Test preview sandbox extracts SQLite header metadata safely."""
    hdr = bytearray(100)
    hdr[:16] = b"SQLite format 3\x00"
    struct.pack_into(">H", hdr, 16, 4096)
    struct.pack_into(">I", hdr, 28, 12)  # 12 pages
    struct.pack_into(">I", hdr, 56, 1)  # UTF-8

    res = sandbox.generate_preview(bytes(hdr) + b"\x00" * 1000, "sqlite")
    assert res.success is True
    assert res.preview_type == "sqlite"
    assert res.metadata.get("page_size") == "4096 bytes"
    assert res.metadata.get("total_pages") == "12"


def test_preview_sandbox_zip_safe_and_slip_detection(sandbox: PreviewSandbox) -> None:
    """Test preview sandbox lists zip entries and flags zip-slip attempts."""
    # 1. Normal safe zip
    buf_safe = io.BytesIO()
    with zipfile.ZipFile(buf_safe, "w") as zf:
        zf.writestr("safe_doc.txt", "Hello World")
        zf.writestr("subfolder/data.csv", "1,2,3")

    res_safe = sandbox.generate_preview(buf_safe.getvalue(), "zip")
    assert res_safe.success is True
    assert res_safe.preview_type == "archive"
    assert res_safe.metadata.get("total_entries") == 2
    assert res_safe.metadata.get("zip_slip_risk") == "None"
    assert len(res_safe.entries) == 2

    # 2. Malicious zip with path traversal (Zip Slip)
    buf_slip = io.BytesIO()
    with zipfile.ZipFile(buf_slip, "w") as zf:
        zf.writestr("../../etc/shadow", "root:x:0:0")

    res_slip = sandbox.generate_preview(buf_slip.getvalue(), "zip")
    assert res_slip.success is True
    assert "DETECTED" in res_slip.metadata.get("zip_slip_risk", "")


def test_preview_sandbox_corrupt_data(sandbox: PreviewSandbox) -> None:
    """Test preview sandbox fails gracefully without unhandled exceptions on corrupt data."""
    garbage = b"\x00\xff\xaa\x55" * 128
    res = sandbox.generate_preview(garbage, "jpg")
    assert res.success is False
    assert res.preview_type == "error"
    assert "Failed to decode" in res.error


def test_file_preview_dialog_with_sandbox(qapp: QApplication, tmp_path: Path) -> None:
    """Test FilePreviewDialog correctly wires PreviewSandbox and renders without hanging."""
    text_content = b"Recovered Forensic Log Data\nStatus: OK"
    img_path = tmp_path / "test_preview_dialog.raw"
    img_path.write_bytes(text_content + b"\x00" * 512)

    cand = RecoveryCandidate(
        candidate_id="cand_test",
        filename="LOG.TXT",
        relative_path="LOG.TXT",
        extension=".txt",
        size_bytes=len(text_content),
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
    )

    with DiskImageReader(img_path) as reader:
        dialog = FilePreviewDialog(candidate=cand, device=reader)
        assert dialog.accessibleName() == "File Preview Dialog"
        assert dialog.verified_candidate.status == CandidateStatus.PREVIEW_VALIDATED
        dialog.close()


def test_preview_sandbox_rejects_oversized_png_bomb_before_decode(sandbox: PreviewSandbox) -> None:
    """M20: Huge image headers exceeding MAX_DECODE_DIM are blocked by QImageReader pre-check."""
    import zlib

    # Minimal valid PNG header claiming 30000 x 30000 pixels in IHDR
    ihdr_data = struct.pack(">IIBBBBB", 30000, 30000, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    fake_big_png = b"\x89PNG\r\n\x1a\n" + ihdr + b"\x00\x00\x00\x00IEND\xaeB`\x82"

    res = sandbox.generate_preview(fake_big_png, "png")
    assert res.success is False
    assert "exceed safe preview limits" in res.error

    cand = RecoveryCandidate(
        candidate_id="c_bomb",
        filename="bomb.png",
        relative_path="bomb.png",
        extension="png",
        size_bytes=len(fake_big_png),
        source_offset=0,
        source_method=RecoverySourceMethod.CARVING,
        status=CandidateStatus.STRUCTURE_VALIDATED,
    )
    updated = sandbox.apply_outcome_to_candidate(cand, res)
    assert updated.status == CandidateStatus.UNVERIFIED
    assert "exceed safe preview limits" in updated.status_reason


def _build_jpeg_with_exif() -> bytes:
    """Attach a minimal valid EXIF APP1 block (Make/Model/DateTimeOriginal) to a JPEG."""
    base_jpeg = _create_minimal_jpeg()
    make_val = b"Canon\x00"
    model_val = b"EOS R5\x00\x00"  # padded to 8 bytes so ExifIFD aligns cleanly
    dt_val = b"2025:01:15 10:20:30\x00"

    ifd0_off = 8
    str_start = ifd0_off + 2 + (3 * 12) + 4  # 50
    make_off = str_start
    model_off = make_off + len(make_val)  # 56
    exif_ifd_off = model_off + len(model_val)  # 64
    dt_off = exif_ifd_off + 2 + 12 + 4  # 82

    tiff = bytearray()
    tiff.extend(b"II*\x00")
    tiff.extend(struct.pack("<I", ifd0_off))
    tiff.extend(struct.pack("<H", 3))
    tiff.extend(struct.pack("<HHII", 0x010F, 2, len(make_val), make_off))
    tiff.extend(struct.pack("<HHII", 0x0110, 2, len(model_val), model_off))
    tiff.extend(struct.pack("<HHII", 0x8769, 4, 1, exif_ifd_off))
    tiff.extend(struct.pack("<I", 0))
    tiff.extend(make_val)
    tiff.extend(model_val)
    tiff.extend(struct.pack("<H", 1))
    tiff.extend(struct.pack("<HHII", 0x9003, 2, len(dt_val), dt_off))
    tiff.extend(struct.pack("<I", 0))
    tiff.extend(dt_val)

    app1_body = b"Exif\x00\x00" + bytes(tiff)
    app1 = b"\xff\xe1" + struct.pack(">H", len(app1_body) + 2) + app1_body
    return base_jpeg[:2] + app1 + base_jpeg[2:]


def test_preview_sandbox_binary_metadata_fallback_never_promotes_to_preview_validated(
    sandbox: PreviewSandbox,
) -> None:
    """Negative security check: fallback binary 'metadata' never promotes to PREVIEW_VALIDATED."""
    res = sandbox.generate_preview(b"\xde\xad\xbe\xef" * 16, "bin")
    assert res.success is True
    assert res.preview_type == "metadata"
    assert "hex_sample" in res.metadata

    initial_statuses: tuple[CandidateStatus, ...] = (
        CandidateStatus.STRUCTURE_VALIDATED,
        CandidateStatus.METADATA_RECOVERED,
        CandidateStatus.UNVERIFIED,
    )
    for initial_status in initial_statuses:
        cand = RecoveryCandidate(
            candidate_id=f"c_{initial_status.name}",
            filename="blob.bin",
            relative_path="blob.bin",
            extension="bin",
            size_bytes=64,
            source_offset=0,
            source_method=RecoverySourceMethod.CARVING,
            status=initial_status,
            status_reason="existing reason",
        )
        updated = sandbox.apply_outcome_to_candidate(cand, res)
        assert updated.status == initial_status
        assert updated.status != CandidateStatus.PREVIEW_VALIDATED
        assert updated.status_reason == "existing reason"


def test_preview_sandbox_app_config_limits_synced() -> None:
    """Sandbox, worker, and dialog limits stay synchronized with AppConfig()."""
    cfg = AppConfig()
    sb = PreviewSandbox()
    assert cfg.max_preview_file_size_bytes == MAX_PREVIEW_INPUT_BYTES
    assert cfg.max_preview_file_size_bytes == preview_worker.MAX_PREVIEW_INPUT_BYTES
    assert cfg.max_preview_file_size_bytes == MAX_PREVIEW_BYTES
    assert cfg.preview_timeout_seconds == DEFAULT_PREVIEW_TIMEOUT_SECONDS
    assert sb.default_timeout == cfg.preview_timeout_seconds
    assert sb.max_input_bytes == cfg.max_preview_file_size_bytes
    assert sb.max_image_dim == cfg.max_preview_image_dimension


def test_preview_sandbox_sqlite_in_memory_tables_and_rows(sandbox: PreviewSandbox) -> None:
    """SQLite preview uses in-memory deserialize to list tables, row counts, and sample rows."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE evidence (id INTEGER PRIMARY KEY, label TEXT);")
    for idx in range(7):
        conn.execute("INSERT INTO evidence (id, label) VALUES (?, ?);", (idx + 1, f"item_{idx}"))
    db_bytes = conn.serialize()
    conn.close()

    res = sandbox.generate_preview(db_bytes, "sqlite")
    assert res.success is True
    assert res.preview_type == "sqlite"
    assert res.metadata.get("schema_status") == "Decoded in-memory"
    assert res.metadata.get("table_count") == 1
    assert len(res.entries) == 1
    entry = res.entries[0]
    assert entry["table"] == "evidence"
    assert entry["row_count"] == 7
    assert entry["columns"] == ["id", "label"]
    assert len(entry["sample_rows"]) == 5  # Capped at 5 sample rows


def test_preview_sandbox_ooxml_odt_extraction_and_dtd_rejection(sandbox: PreviewSandbox) -> None:
    """OOXML/ODT extracts capped text preview, lists entries, and rejects DTDs."""
    buf_docx = io.BytesIO()
    with zipfile.ZipFile(buf_docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'>"
            "<w:body><w:p><w:r><w:t>Confidential DOCX Body</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    res_docx = sandbox.generate_preview(buf_docx.getvalue(), "docx")
    assert res_docx.success is True
    assert res_docx.preview_type == "document"
    assert "Confidential DOCX Body" in res_docx.content
    assert len(res_docx.entries) == 1

    buf_odt = io.BytesIO()
    with zipfile.ZipFile(buf_odt, "w") as zf:
        zf.writestr(
            "content.xml",
            "<office:document-content "
            "xmlns:office='urn:oasis:names:tc:opendocument:xmlns:office:1.0' "
            "xmlns:text='urn:oasis:names:tc:opendocument:xmlns:text:1.0'>"
            "<office:body><office:text>"
            "<text:p>ODT Recovered Paragraph</text:p>"
            "</office:text></office:body></office:document-content>",
        )
    res_odt = sandbox.generate_preview(buf_odt.getvalue(), "odt")
    assert res_odt.success is True
    assert res_odt.preview_type == "document"
    assert "ODT Recovered Paragraph" in res_odt.content

    # DTD / XXE attempt is safely ignored (no entity expansion)
    buf_xxe = io.BytesIO()
    with zipfile.ZipFile(buf_xxe, "w") as zf:
        zf.writestr(
            "word/document.xml",
            "<?xml version='1.0'?><!DOCTYPE foo [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>]>"
            "<doc>&xxe;</doc>",
        )
    res_xxe = sandbox.generate_preview(buf_xxe.getvalue(), "docx")
    assert res_xxe.success is True
    assert res_xxe.content == ""


def test_preview_sandbox_pdf_metadata(sandbox: PreviewSandbox) -> None:
    """PDF preview extracts version, page count, and Info dictionary safely."""
    pdf_bytes = (
        b"%PDF-1.7\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Count 4 /Kids [] >> endobj\n"
        b"3 0 obj << /Title (Incident Report) /Author (Analyst) /Producer (RecoverX) >> endobj\n"
        b"%%EOF\n"
    )
    res = sandbox.generate_preview(pdf_bytes, "pdf")
    assert res.success is True
    assert res.preview_type == "pdf"
    assert res.metadata.get("pdf_version") == "1.7"
    assert res.metadata.get("page_count") == "4"
    assert res.metadata.get("title") == "Incident Report"
    assert res.metadata.get("producer") == "RecoverX"
    assert res.metadata.get("eof_marker") == "Present"


def test_preview_sandbox_tiff_and_jpeg_exif(qapp: QApplication, sandbox: PreviewSandbox) -> None:
    """Image preview decodes TIFF and extracts EXIF Make/Model/DateTimeOriginal safely."""
    jpeg_exif = _build_jpeg_with_exif()
    res_jpg = sandbox.generate_preview(jpeg_exif, "jpg")
    assert res_jpg.success is True
    assert res_jpg.preview_type == "image"
    assert res_jpg.metadata.get("camera_make") == "Canon"
    assert res_jpg.metadata.get("camera_model") == "EOS R5"
    assert res_jpg.metadata.get("date_time_original") == "2025:01:15 10:20:30"

    # Build minimal valid TIFF via Qt
    from PySide6.QtCore import QBuffer, QIODevice

    img = QImage(2, 2, QImage.Format.Format_RGB32)
    img.fill(0xFF112233)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if img.save(buf, "TIFF"):  # type: ignore[call-overload]
        tiff_bytes = bytes(buf.data().data())
        res_tif = sandbox.generate_preview(tiff_bytes, "tif")
        assert res_tif.success is True
        assert res_tif.preview_type == "image"
        assert res_tif.metadata.get("width") == 2
        assert res_tif.metadata.get("height") == 2


def test_preview_sandbox_m4a_audio_and_rtf_text(sandbox: PreviewSandbox) -> None:
    """m4a routes to preview_audio and rtf cleans markup in preview_text."""
    mvhd = struct.pack(">4sIIIIII", b"mvhd", 0, 0, 0, 1000, 5000, 0)
    m4a_bytes = struct.pack(">I4s4s", 16, b"ftyp", b"M4A ") + b"\x00\x00\x00\x00" + mvhd
    res_m4a = sandbox.generate_preview(m4a_bytes, "m4a")
    assert res_m4a.success is True
    assert res_m4a.preview_type == "audio"
    assert res_m4a.metadata.get("major_brand") == "M4A"
    assert "5.0 seconds" in res_m4a.metadata.get("duration", "")

    rtf_bytes = b"{\\rtf1\\ansi{\\fonttbl{\\f0 Arial;}}\\pard Recovered RTF\\par Second\\tab Line}"
    res_rtf = sandbox.generate_preview(rtf_bytes, "rtf")
    assert res_rtf.success is True
    assert res_rtf.preview_type == "text"
    assert "Arial" not in res_rtf.content
    assert "Recovered RTF" in res_rtf.content
    assert "Second\tLine" in res_rtf.content
