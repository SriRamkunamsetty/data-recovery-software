"""Unit tests for `recoverx recover` CLI command."""

import json
from pathlib import Path

import pytest

from recoverx.cli import main
from recoverx.infrastructure.storage.fixtures import SyntheticImageBuilder
from tests.fixtures.sample_files import create_minimal_png


@pytest.fixture
def cli_image_and_dest(tmp_path: Path) -> tuple[Path, Path]:
    png_data = create_minimal_png()
    builder = SyntheticImageBuilder(total_size_bytes=64 * 1024)
    builder.add_file("icon.png", png_data, offset=2048)
    manifest = builder.build(tmp_path / "cli_source.img")

    dest_dir = tmp_path / "cli_recovered"
    dest_dir.mkdir()
    return manifest.image_path, dest_dir


def test_cli_recover_json_output(
    cli_image_and_dest: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    img_path, dest_dir = cli_image_and_dest

    exit_code = main(["recover", str(img_path), str(dest_dir), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert isinstance(data, list)
    assert len(data) == 1
    assert data[0]["status"] == "success"
    assert data[0]["bytes_written"] == 69
    assert data[0]["hash_verified"] is True

    # Verify file was written to disk
    recovered_file = Path(data[0]["destination_path"])
    assert recovered_file.exists()


def test_cli_recover_table_output(
    cli_image_and_dest: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    img_path, dest_dir = cli_image_and_dest

    exit_code = main(["recover", str(img_path), str(dest_dir)])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "Recovered 1 file(s)" in captured.out
    assert "success" in captured.out


def test_cli_recover_missing_image(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["recover", "missing_image.img", str(tmp_path)])
    assert exit_code == 1

    captured = capsys.readouterr()
    assert "Error: Disk image not found" in captured.err


def test_cli_recover_fat_metadata(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test `recoverx recover` recovers deleted files from a FAT32 filesystem."""
    from recoverx.domain.enums import FileSystemType
    from tests.fixtures.fat_builder import SyntheticFatBuilder

    png_data = create_minimal_png()
    builder = SyntheticFatBuilder(fs_type=FileSystemType.FAT32, volume_label="REC_FAT")
    builder.add_file("Recovered_Image.png", png_data, is_deleted=True)
    manifest = builder.build(tmp_path / "fat_source.img")

    dest_dir = tmp_path / "fat_recovered_dir"
    dest_dir.mkdir()

    exit_code = main(["recover", str(manifest.image_path), str(dest_dir), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert len(data) == 1
    assert data[0]["status"] == "success"
    out_file = Path(data[0]["destination_path"])
    assert out_file.exists()
    assert out_file.name == "Recovered_Image.png"
    assert out_file.read_bytes() == png_data


def test_cli_recover_exfat_metadata(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test `recoverx recover` recovers deleted files from an exFAT filesystem."""
    from tests.fixtures.exfat_builder import SyntheticExFatBuilder

    png_data = create_minimal_png()
    builder = SyntheticExFatBuilder(volume_label="REC_EXFAT")
    builder.add_file("ExFatRecovered.png", png_data, is_deleted=True, no_fat_chain=True)
    manifest = builder.build(tmp_path / "exfat_source.img")

    dest_dir = tmp_path / "exfat_recovered_dir"
    dest_dir.mkdir()

    exit_code = main(["recover", str(manifest.image_path), str(dest_dir), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert len(data) == 1
    assert data[0]["status"] == "success"
    out_file = Path(data[0]["destination_path"])
    assert out_file.exists()
    assert out_file.name == "ExFatRecovered.png"
    assert out_file.read_bytes() == png_data


def test_cli_recover_closes_handle_on_destination_error_and_routes_raw_drive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """_handle_recover closes device handle even if validate_destination_directory raises."""
    from unittest.mock import patch

    from recoverx.infrastructure.storage.image import DiskImageReader
    from recoverx.infrastructure.storage.memory import MemoryBlockDevice
    from recoverx.infrastructure.storage.resolver import DestinationOnSourceError

    img_path = tmp_path / "handle_leak_check.img"
    img_path.write_bytes(b"\x00" * 16384)
    opened_readers: list[DiskImageReader] = []
    orig_reader_cls = DiskImageReader

    def tracked_open(source: str, allow_fixed: bool = False) -> DiskImageReader:
        r = orig_reader_cls(Path(source))
        opened_readers.append(r)
        return r

    with (
        patch("recoverx.cli._open_source_device", side_effect=tracked_open),
        patch(
            "recoverx.cli.validate_destination_directory",
            side_effect=DestinationOnSourceError("same volume"),
        ),
    ):
        rc = main(["recover", str(img_path), str(tmp_path / "dest")])

    assert rc == 1
    assert len(opened_readers) == 1
    assert opened_readers[0].is_closed is True
    assert "Destination safety error" in capsys.readouterr().err

    mem_dev = MemoryBlockDevice(b"\x00" * 32768)
    with (
        patch("recoverx.cli._open_source_device", return_value=mem_dev) as open_mock,
        patch("recoverx.cli.validate_destination_directory", return_value=tmp_path / "dest"),
    ):
        (tmp_path / "dest").mkdir(exist_ok=True)
        rc_raw = main(
            [
                "recover",
                r"\\.\PhysicalDrive3",
                str(tmp_path / "dest"),
                "--allow-fixed-disk",
                "--workers",
                "2",
                "--json",
            ]
        )
        assert rc_raw == 0
        open_mock.assert_called_once_with(r"\\.\PhysicalDrive3", allow_fixed=True)
