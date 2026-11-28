"""Unit tests for `recoverx scan` CLI command."""

import json
from pathlib import Path

import pytest

from recoverx.cli import main
from recoverx.infrastructure.storage.fixtures import SyntheticImageBuilder
from tests.fixtures.sample_files import create_minimal_png


@pytest.fixture
def cli_test_image(tmp_path: Path) -> Path:
    png_data = create_minimal_png()
    builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
    builder.add_file("sample.png", png_data, offset=4096)
    manifest = builder.build(tmp_path / "cli_scan.img")
    return manifest.image_path


def test_cli_scan_json_output(cli_test_image: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test `recoverx scan IMAGE --json` outputs valid machine-readable JSON."""
    exit_code = main(["scan", str(cli_test_image), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert isinstance(data, list)
    assert len(data) == 1
    item = data[0]
    assert item["extension"] == "png"
    assert item["source_offset"] == 4096
    assert item["status"] == "Structure validated"
    assert item["sha256"] is not None


def test_cli_scan_table_output(cli_test_image: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test `recoverx scan IMAGE` without --json prints human-readable table."""
    exit_code = main(["scan", str(cli_test_image)])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "Discovered 1 candidate(s)" in captured.out
    assert "png" in captured.out
    assert "0x00001000" in captured.out


def test_cli_scan_missing_file_returns_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test non-existent file produces error code 1."""
    exit_code = main(["scan", "nonexistent_disk_image.img"])
    assert exit_code == 1

    captured = capsys.readouterr()
    assert "Error: Disk image not found" in captured.err


def test_cli_scan_fat_metadata(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test `recoverx scan` detects FAT filesystem and recovers deleted files via metadata."""
    from recoverx.domain.enums import FileSystemType
    from tests.fixtures.fat_builder import SyntheticFatBuilder

    png_data = create_minimal_png()
    builder = SyntheticFatBuilder(fs_type=FileSystemType.FAT32, volume_label="CLI_FAT")
    builder.add_file("DeletedPhoto.png", png_data, is_deleted=True)
    manifest = builder.build(tmp_path / "fat_cli.img")

    exit_code = main(["scan", str(manifest.image_path), "--no-carve", "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert len(data) == 1
    assert data[0]["filename"] == "DeletedPhoto.png"
    assert data[0]["status"] == "Structure validated"


def test_cli_scan_exfat_metadata(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Test `recoverx scan` detects exFAT filesystem and recovers deleted files via metadata."""
    from tests.fixtures.exfat_builder import SyntheticExFatBuilder

    png_data = create_minimal_png()
    builder = SyntheticExFatBuilder(volume_label="CLI_EXFAT")
    builder.add_file("ExFatDeleted.png", png_data, is_deleted=True, no_fat_chain=True)
    manifest = builder.build(tmp_path / "exfat_cli.img")

    exit_code = main(["scan", str(manifest.image_path), "--no-carve", "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert len(data) == 1
    assert data[0]["filename"] == "ExFatDeleted.png"
    assert data[0]["status"] == "Structure validated"


def test_cli_scan_enforces_triage_can_scan_and_routes_raw_drive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI scan halts on BitLocker triage and routes raw drives via _open_source_device."""
    from unittest.mock import patch

    from recoverx.infrastructure.storage.memory import MemoryBlockDevice

    # 1. BitLocker image halted by triage
    fve_path = tmp_path / "bitlocker.img"
    fve_buf = bytearray(32768)
    fve_buf[3:11] = b"-FVE-FS-"
    fve_path.write_bytes(bytes(fve_buf))

    exit_code = main(["scan", str(fve_path)])
    assert exit_code == 1
    err = capsys.readouterr().err
    assert "Encrypted volume" in err or "BitLocker" in err

    # 2. Raw drive path routed via _open_source_device with allow_fixed=True & flags
    mem_dev = MemoryBlockDevice(b"\x00" * 32768)
    with patch("recoverx.cli._open_source_device", return_value=mem_dev) as open_mock:
        exit_raw = main(
            [
                "scan",
                r"\\.\PhysicalDrive2",
                "--allow-fixed-disk",
                "--workers",
                "2",
                "--fragment-reassembly",
                "--check-wraparound",
                "--json",
            ]
        )
        assert exit_raw == 0
        open_mock.assert_called_once_with(r"\\.\PhysicalDrive2", allow_fixed=True)


def test_cli_report_exports_json_and_html(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`recoverx report --session-id ... --out ...` exports JSON and HTML via SessionService."""
    from recoverx.domain.enums import FileSystemType
    from recoverx.infrastructure.persistence.db import DatabaseManager
    from recoverx.infrastructure.storage.image import DiskImageReader
    from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
    from recoverx.services.session_service import SessionService
    from tests.fixtures.fat_builder import SyntheticFatBuilder

    img_path = tmp_path / "report_src.img"
    builder = SyntheticFatBuilder(fs_type=FileSystemType.FAT32, volume_label="REP_FAT")
    builder.add_file("NOTE.TXT", b"Forensic note payload", is_deleted=True)
    builder.build(img_path)

    db_path = tmp_path / "work" / "recoverx.db"
    work_dir = tmp_path / "work"
    db_mgr = DatabaseManager(db_path)
    resolver = FakeVolumeIdentityResolver()
    svc = SessionService(db_manager=db_mgr, resolver=resolver, work_directory=work_dir)
    with DiskImageReader(img_path) as reader:
        session = svc.create_session(str(img_path), reader, name="CLI Report Session")
        svc.run_scan(session.session_id, reader, enable_carving=False)
    db_mgr.close()

    json_out = tmp_path / "out" / "rep.json"
    html_out = tmp_path / "out" / "rep.html"

    rc_json = main(
        ["report", "--session-id", session.session_id, "--out", str(json_out), "--db", str(db_path)]
    )
    assert rc_json == 0
    assert json_out.exists()
    rep_obj = json.loads(json_out.read_text(encoding="utf-8"))
    assert rep_obj["session_id"] == session.session_id
    assert rep_obj["scan_summary"]["total_candidates"] >= 1

    rc_html = main(
        ["report", "--session-id", session.session_id, "--out", str(html_out), "--db", str(db_path)]
    )
    assert rc_html == 0
    assert html_out.exists()
    assert "NOTE.TXT" in html_out.read_text(encoding="utf-8")
