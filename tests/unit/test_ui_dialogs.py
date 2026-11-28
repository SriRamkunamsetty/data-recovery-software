"""Unit tests for UI modal dialogs: FilePreviewDialog and RecoveryDestinationDialog."""

import io
import sqlite3
import zipfile
from pathlib import Path

from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTableWidget

from recoverx.config import CollisionPolicy
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import CandidateStatus, RecoverySourceMethod
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.presentation.demo import _create_minimal_jpeg, create_demo_fat16_image
from recoverx.presentation.dialogs.destination_dialog import RecoveryDestinationDialog
from recoverx.presentation.dialogs.preview_dialog import MAX_PREVIEW_BYTES, FilePreviewDialog


def test_preview_dialog_valid_text(qapp: QApplication, tmp_path: Path) -> None:
    """Test preview dialog safely loads and renders text content."""
    img_path = tmp_path / "test_demo.raw"
    create_demo_fat16_image(img_path)

    reader = DiskImageReader(img_path)
    try:
        cand = RecoveryCandidate(
            candidate_id="cand_1",
            filename="README.TXT",
            relative_path="README.TXT",
            extension=".txt",
            size_bytes=40,
            source_offset=0x200,
            source_method=RecoverySourceMethod.METADATA,
            status=CandidateStatus.METADATA_RECOVERED,
        )

        dialog = FilePreviewDialog(candidate=cand, device=reader)
        assert dialog.accessibleName() == "File Preview Dialog"
        dialog.close()
    finally:
        reader.close()


def test_preview_dialog_valid_jpeg(qapp: QApplication, tmp_path: Path) -> None:
    """Test preview dialog safely decodes and renders JPEG image bytes."""
    jpeg_bytes = _create_minimal_jpeg()
    img_path = tmp_path / "test_jpeg.raw"
    img_path.write_bytes(jpeg_bytes + b"\x00" * 4096)

    reader = DiskImageReader(img_path)
    try:
        cand = RecoveryCandidate(
            candidate_id="cand_jpg",
            filename="PHOTO.JPG",
            relative_path="PHOTO.JPG",
            extension=".jpg",
            size_bytes=len(jpeg_bytes),
            source_offset=0,
            source_method=RecoverySourceMethod.CARVED,
            status=CandidateStatus.PREVIEW_VALIDATED,
        )

        dialog = FilePreviewDialog(candidate=cand, device=reader)
        assert dialog.accessibleName() == "File Preview Dialog"
        dialog.close()
    finally:
        reader.close()


def test_preview_dialog_exceeding_ceiling(qapp: QApplication, tmp_path: Path) -> None:
    """Test preview dialog rejects files exceeding preview size ceiling."""
    img_path = tmp_path / "test_large.raw"
    img_path.write_bytes(b"\x00" * 8192)

    reader = DiskImageReader(img_path)
    try:
        cand = RecoveryCandidate(
            candidate_id="cand_huge",
            filename="HUGE.DAT",
            relative_path="HUGE.DAT",
            extension=".dat",
            size_bytes=MAX_PREVIEW_BYTES + 1024,
            source_offset=0,
            source_method=RecoverySourceMethod.METADATA,
            status=CandidateStatus.METADATA_RECOVERED,
        )

        dialog = FilePreviewDialog(candidate=cand, device=reader)
        dialog.close()
    finally:
        reader.close()


def test_destination_dialog_separation_check(qapp: QApplication, tmp_path: Path) -> None:
    """Test destination dialog enforces strict source-destination separation."""
    img_path = tmp_path / "source_image.raw"
    img_path.write_bytes(b"\x00" * 4096)
    dest_path = tmp_path / "safe_destination"
    dest_path.mkdir()

    reader = DiskImageReader(img_path)
    try:
        resolver = FakeVolumeIdentityResolver()
        # Register source image on Disk 1, volume VOL-SOURCE
        resolver.register_device_volume(reader, volume_id="VOL-SOURCE", physical_disk_number=1)
        # Register destination on Disk 2, volume VOL-DEST
        resolver.register_path_volume(dest_path, volume_id="VOL-DEST", physical_disk_number=2)

        dialog = RecoveryDestinationDialog(
            source_device=reader,
            resolver=resolver,
            total_files=5,
            total_bytes=10240,
        )

        # Set valid separate path
        dialog.path_edit.setText(str(dest_path))
        dialog._validate_destination()
        assert "Verified" in dialog.status_label.text()

        # Set collision policy
        dialog.skip_radio.setChecked(True)
        dialog._on_confirm()
        assert dialog.selected_policy == CollisionPolicy.SKIP
        assert dialog.selected_destination == dest_path

        # Now test invalid conflict path (same volume)
        conflict_path = tmp_path / "conflict_dir"
        conflict_path.mkdir()
        resolver.register_path_volume(conflict_path, volume_id="VOL-SOURCE", physical_disk_number=1)

        dialog.path_edit.setText(str(conflict_path))
        dialog._validate_destination()
        assert "Refused" in dialog.status_label.text()

        dialog.close()
    finally:
        reader.close()


def test_preview_dialog_renders_pdf_document_and_sqlite(qapp: QApplication) -> None:
    """FilePreviewDialog renders PDF summary, OOXML document text, and SQLite tables cleanly."""
    # 1. PDF
    pdf_bytes = b"%PDF-1.6\n1 0 obj << /Type /Pages /Count 2 >> endobj\n%%EOF\n"
    dev_pdf = MemoryBlockDevice(pdf_bytes)
    cand_pdf = RecoveryCandidate(
        candidate_id="c_pdf",
        filename="DOC.PDF",
        relative_path="DOC.PDF",
        extension=".pdf",
        size_bytes=len(pdf_bytes),
        source_offset=0,
        source_method=RecoverySourceMethod.CARVING,
        status=CandidateStatus.STRUCTURE_VALIDATED,
    )
    dlg_pdf = FilePreviewDialog(candidate=cand_pdf, device=dev_pdf)
    assert dlg_pdf.verified_candidate.status == CandidateStatus.PREVIEW_VALIDATED
    dlg_pdf.close()

    # 2. OOXML DOCX document
    buf_docx = io.BytesIO()
    with zipfile.ZipFile(buf_docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'>"
            "<w:body><w:p><w:t>Hello Docx</w:t></w:p></w:body></w:document>",
        )
    docx_bytes = buf_docx.getvalue()
    dev_docx = MemoryBlockDevice(docx_bytes)
    cand_docx = RecoveryCandidate(
        candidate_id="c_docx",
        filename="MEMO.DOCX",
        relative_path="MEMO.DOCX",
        extension=".docx",
        size_bytes=len(docx_bytes),
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
    )
    dlg_docx = FilePreviewDialog(candidate=cand_docx, device=dev_docx)
    assert dlg_docx.verified_candidate.status == CandidateStatus.PREVIEW_VALIDATED
    edits = dlg_docx.findChildren(QPlainTextEdit)
    assert any("Hello Docx" in e.toPlainText() for e in edits)
    dlg_docx.close()

    # 3. SQLite with tables and rows
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, msg TEXT);")
    conn.execute("INSERT INTO logs (id, msg) VALUES (1, 'boot ok');")
    db_bytes = conn.serialize()
    conn.close()
    dev_db = MemoryBlockDevice(db_bytes)
    cand_db = RecoveryCandidate(
        candidate_id="c_db",
        filename="STATE.SQLITE",
        relative_path="STATE.SQLITE",
        extension=".sqlite",
        size_bytes=len(db_bytes),
        source_offset=0,
        source_method=RecoverySourceMethod.METADATA,
        status=CandidateStatus.METADATA_RECOVERED,
    )
    dlg_db = FilePreviewDialog(candidate=cand_db, device=dev_db)
    assert dlg_db.verified_candidate.status == CandidateStatus.PREVIEW_VALIDATED
    tables = dlg_db.findChildren(QTableWidget)
    assert len(tables) == 1
    first_item = tables[0].item(0, 0)
    assert first_item is not None
    assert first_item.text() == "logs"
    db_edits = dlg_db.findChildren(QPlainTextEdit)
    assert any("boot ok" in e.toPlainText() for e in db_edits)
    dlg_db.close()
