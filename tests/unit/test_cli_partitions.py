"""Unit tests for `recoverx partitions` CLI command."""

import json
from pathlib import Path

import pytest

from recoverx.cli import main
from tests.fixtures.partition_builder import SyntheticPartitionBuilder


def test_cli_partitions_mbr_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    builder = SyntheticPartitionBuilder(total_sectors=10000)
    builder.add_partition(start_lba=2048, sector_count=4096, name="Test Part")
    image_data = builder.build_mbr_image()

    img_path = tmp_path / "cli_part_mbr.img"
    img_path.write_bytes(image_data)

    exit_code = main(["partitions", str(img_path), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["table_type"] == "MBR"
    assert len(data["partitions"]) == 1
    assert data["partitions"][0]["start_sector"] == 2048
    assert data["partitions"][0]["sector_count"] == 4096


def test_cli_partitions_gpt_damaged_primary_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    builder = SyntheticPartitionBuilder(total_sectors=10000)
    builder.add_partition(start_lba=2048, sector_count=4096, name="Backup Recov")
    image_data = builder.build_gpt_image(corrupt_primary_header_crc=True)

    img_path = tmp_path / "cli_damaged_gpt.img"
    img_path.write_bytes(image_data)

    exit_code = main(["partitions", str(img_path), "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["table_type"] == "GPT"
    assert data["gpt_health"] == "Backup valid, primary corrupt"
    assert len(data["partitions"]) == 1
    assert data["partitions"][0]["name"] == "Backup Recov"


def test_cli_partitions_human_readable_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    builder = SyntheticPartitionBuilder(total_sectors=10000)
    builder.add_partition(start_lba=2048, sector_count=4096, name="Data Volume")
    image_data = builder.build_mbr_image()

    img_path = tmp_path / "cli_table.img"
    img_path.write_bytes(image_data)

    exit_code = main(["partitions", str(img_path)])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "Partition Scheme: MBR" in captured.out
    assert "Discovered 1 partition(s):" in captured.out
    assert "2048" in captured.out


def test_cli_partitions_routes_raw_drive_with_allow_fixed(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`recoverx partitions` routes raw drive paths through _open_source_device."""
    from unittest.mock import patch

    from recoverx.infrastructure.storage.memory import MemoryBlockDevice

    builder = SyntheticPartitionBuilder(total_sectors=4096)
    builder.add_partition(start_lba=2048, sector_count=1024, name="Raw Part")
    mem_dev = MemoryBlockDevice(bytes(builder.build_mbr_image()))

    with patch("recoverx.cli._open_source_device", return_value=mem_dev) as open_mock:
        rc = main(["partitions", r"\\.\PhysicalDrive4", "--allow-fixed-disk", "--json"])

    assert rc == 0
    open_mock.assert_called_once_with(r"\\.\PhysicalDrive4", allow_fixed=True)
    data = json.loads(capsys.readouterr().out)
    assert len(data["partitions"]) == 1
