"""Unit and end-to-end tests for read-only ext4 recovery and engine integration."""

import hashlib
import json
import struct
from pathlib import Path

import pytest

from recoverx.domain.device import DeviceIdentity
from recoverx.domain.enums import (
    AllocationState,
    CandidateStatus,
    DeviceTriageStatus,
    FileSystemType,
    RecoverySourceMethod,
)
from recoverx.domain.session import DeviceTriageResult
from recoverx.filesystems.ext4.directory import (
    EXT4_FT_DIR,
    EXT4_ROOT_INO,
    Ext4DirectoryWalker,
)
from recoverx.filesystems.ext4.inode import Ext4GroupDescriptorTable, Ext4InodeReader
from recoverx.filesystems.ext4.parser import Ext4FileSystem
from recoverx.filesystems.ext4.superblock import Ext4Superblock
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.memory import MemoryBlockDevice
from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver
from recoverx.partitions.scanner import LostVolumeScanner
from recoverx.services.device_triage_service import DeviceTriageService
from recoverx.services.recovery_service import RecoveryService
from recoverx.services.report_service import ForensicReportData, ReportService
from recoverx.services.scan_coordinator import ScanCoordinator
from tests.fixtures.ext4_builder import SyntheticExt4Builder
from tests.fixtures.sample_files import create_minimal_png


def test_ext4_recovery_slack_overwritten_fragmented_and_extract(tmp_path: Path) -> None:
    """Verify active, slack-deleted, overwritten, subdir, and multi-extent ext4 recovery."""
    png_data = create_minimal_png()
    # Multi-block fragmented PNG (> 2 blocks at 4096 B/block)
    frag_png = png_data + (b"\x41" * (4096 * 2 + 123))
    subdir_text = b"Forensic subdirectory note inside ext4."
    active_text = b"Active live file content on ext4."
    overwritten_data = b"Overwritten payload whose blocks were reallocated."

    builder = SyntheticExt4Builder(volume_label="EXT4_MAIN", block_size=4096)
    builder.add_file("active.txt", active_text, is_deleted=False)
    builder.add_file(
        "deleted.png",
        png_data,
        is_deleted=True,
        created_time=1700000100,
        modified_time=1700000200,
    )
    builder.add_file(
        "summary.txt",
        subdir_text,
        subpath="Docs/Reports",
        is_deleted=True,
    )
    builder.add_file(
        "overwritten.bin",
        overwritten_data,
        is_deleted=True,
        is_overwritten=True,
    )
    builder.add_file(
        "fragmented.png",
        frag_png,
        is_deleted=True,
        fragmented=True,
    )

    manifest = builder.build(tmp_path / "ext4_main.img")
    fs = Ext4FileSystem()

    with DiskImageReader(manifest.image_path) as reader:
        assert fs.detect(reader) is True
        info = fs.get_fs_info(reader)
        assert info is not None
        assert info.fs_type == FileSystemType.EXT4
        assert info.volume_label == "EXT4_MAIN"
        assert info.cluster_size_bytes == 4096
        assert info.is_damaged is False

        # Deleted-only recovery
        deleted_cands = fs.recover_candidates(reader, include_active=False)
        by_name = {c.filename: c for c in deleted_cands}

        assert "active.txt" not in by_name

        # 1. Deleted intact PNG in directory slack
        del_png = by_name["deleted.png"]
        assert del_png.status == CandidateStatus.STRUCTURE_VALIDATED
        assert del_png.allocation_state == AllocationState.DELETED_CHAIN_ASSUMED
        assert del_png.size_bytes == len(png_data)
        assert del_png.sha256_hash == hashlib.sha256(png_data).hexdigest()
        assert del_png.created_at == 1700000100.0
        assert del_png.modified_at == 1700000200.0

        # 2. Deleted file in nested subdirectory
        sub_txt = by_name["summary.txt"]
        assert sub_txt.relative_path == "Docs/Reports/summary.txt"
        assert sub_txt.status == CandidateStatus.METADATA_RECOVERED
        assert sub_txt.allocation_state == AllocationState.DELETED_CHAIN_ASSUMED
        assert sub_txt.sha256_hash == hashlib.sha256(subdir_text).hexdigest()

        # 3. Overwritten file (block bitmap bits set)
        over = by_name["overwritten.bin"]
        assert over.status == CandidateStatus.UNVERIFIED
        assert over.allocation_state == AllocationState.OVERWRITTEN

        # 4. Multi-extent fragmented file
        frag = by_name["fragmented.png"]
        assert frag.status == CandidateStatus.STRUCTURE_VALIDATED
        assert frag.allocation_state == AllocationState.DELETED_CHAIN_ASSUMED
        assert len(frag.data_extents) >= 3
        assert frag.size_bytes == len(frag_png)
        assert frag.sha256_hash == hashlib.sha256(frag_png).hexdigest()

        # 5. Extract intact candidates via RecoveryService and verify SHA-256
        dest_dir = tmp_path / "extracted"
        dest_dir.mkdir()
        resolver = FakeVolumeIdentityResolver()
        rec_svc = RecoveryService(resolver=resolver)
        extract_targets = [del_png, sub_txt, frag]
        results = rec_svc.recover_candidates(reader, dest_dir, extract_targets)
        assert len(results) == 3
        assert all(r.is_successful and r.hash_verified for r in results)
        assert (dest_dir / "fragmented.png").read_bytes() == frag_png
        assert (dest_dir / "Docs" / "Reports" / "summary.txt").read_bytes() == subdir_text

        # 6. include_active=True includes active.txt
        all_cands = fs.recover_candidates(reader, include_active=True)
        all_by_name = {c.filename: c for c in all_cands}
        assert "active.txt" in all_by_name
        act = all_by_name["active.txt"]
        assert act.status == CandidateStatus.METADATA_RECOVERED
        assert act.allocation_state == AllocationState.ALLOCATED
        assert act.sha256_hash == hashlib.sha256(active_text).hexdigest()


def test_ext4_depth1_extent_tree_and_unwritten_extent(tmp_path: Path) -> None:
    """Verify depth-1 extent index nodes and unwritten (ee_len > 32768) sparse extents."""
    payload = b"HEAD_" + (b"Z" * (4096 * 2 + 10))
    builder = SyntheticExt4Builder(volume_label="DEPTH1", block_size=4096)
    builder.add_file(
        "deep_sparse.bin",
        payload,
        is_deleted=True,
        fragmented=True,
        depth_1_tree=True,
        has_unwritten_extent=True,
    )
    manifest = builder.build(tmp_path / "ext4_depth1.img")
    expected = manifest.get_file("deep_sparse.bin")
    assert expected is not None

    fs = Ext4FileSystem()
    with DiskImageReader(manifest.image_path) as reader:
        cands = fs.recover_candidates(reader, include_active=False)
        assert len(cands) == 1
        cand = cands[0]
        assert cand.filename == "deep_sparse.bin"
        assert cand.size_bytes == expected.size_bytes
        assert cand.status == CandidateStatus.METADATA_RECOVERED
        assert cand.sha256_hash == expected.sha256_hash
        assert any(off == -1 for off, _ in cand.data_extents)


def test_ext4_legacy_direct_and_single_indirect_1024b_blocks(tmp_path: Path) -> None:
    """Verify legacy direct (0..11) and single-indirect (12) blocks with 1024B block size."""
    # 15 blocks * 1024 B = 15360 B -> requires 12 direct + 3 single-indirect pointers
    payload = b"".join(bytes([65 + i]) * 1024 for i in range(15))
    builder = SyntheticExt4Builder(
        volume_label="LEGACY_EXT2",
        block_size=1024,
        blocks_per_group=256,
        inode_size=128,
        is_64bit=False,
        use_extents=False,
    )
    builder.add_file("legacy_big.bin", payload, is_deleted=True, use_extents=False)
    manifest = builder.build(tmp_path / "ext4_legacy.img")

    fs = Ext4FileSystem()
    with DiskImageReader(manifest.image_path) as reader:
        assert fs.detect(reader) is True
        info = fs.get_fs_info(reader)
        assert info is not None
        assert info.cluster_size_bytes == 1024

        cands = fs.recover_candidates(reader, include_active=False)
        assert len(cands) == 1
        cand = cands[0]
        assert cand.filename == "legacy_big.bin"
        assert cand.size_bytes == len(payload)
        assert cand.sha256_hash == hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("block_size", [1024, 4096])
def test_ext4_backup_superblock_fallback(tmp_path: Path, block_size: int) -> None:
    """Verify recovery via group 1 backup superblock when primary superblock is wiped."""
    png_data = create_minimal_png()
    builder = SyntheticExt4Builder(
        volume_label="BACKUP_EXT4",
        block_size=block_size,
        corrupt_primary_superblock=True,
    )
    builder.add_file("rescued.png", png_data, is_deleted=True)
    manifest = builder.build(tmp_path / f"ext4_backup_{block_size}.img")

    fs = Ext4FileSystem()
    with DiskImageReader(manifest.image_path) as reader:
        assert fs.detect(reader) is True
        info = fs.get_fs_info(reader)
        assert info is not None
        assert info.fs_type == FileSystemType.EXT4
        assert info.is_damaged is True
        assert "backup superblock" in info.damage_notes.lower()

        cands = fs.recover_candidates(reader, include_active=False)
        assert len(cands) == 1
        assert cands[0].filename == "rescued.png"
        assert cands[0].status == CandidateStatus.STRUCTURE_VALIDATED
        assert cands[0].sha256_hash == hashlib.sha256(png_data).hexdigest()


def test_ext4_directory_cycle_detection_and_entry_cap(tmp_path: Path) -> None:
    """Verify directory loop (subdir -> root) terminates and max_entries cap holds."""
    builder = SyntheticExt4Builder(volume_label="CYCLE_EXT4", block_size=4096)
    builder.add_file("a.txt", b"AAA", subpath="Sub", is_deleted=True)
    builder.add_file("b.txt", b"BBB", subpath="Sub", is_deleted=True)
    raw, _ = builder.build_bytes()

    # Inject a cyclic directory entry "loop" -> EXT4_ROOT_INO inside "Sub"'s block
    mem = MemoryBlockDevice(bytes(raw))
    sb = Ext4Superblock.from_reader(mem)
    bgdt = Ext4GroupDescriptorTable.from_reader(mem, sb)
    inode_reader = Ext4InodeReader(mem, sb, bgdt)

    # Locate Sub's directory block by walking root first
    root_inode = inode_reader.read_inode(EXT4_ROOT_INO)
    assert root_inode is not None
    root_extents, _, _ = inode_reader.resolve_data_extents(root_inode)
    root_off = root_extents[0][0]
    # Find 'Sub' inode from root block
    sub_ino = None
    pos = 0
    while pos + 8 <= 4096:
        ino, rec_len, nlen, _ft = struct.unpack_from("<IHBB", raw, root_off + pos)
        if rec_len < 8:
            break
        name = raw[root_off + pos + 8 : root_off + pos + 8 + nlen]
        if name == b"Sub":
            sub_ino = ino
            break
        pos += rec_len
    assert sub_ino is not None

    sub_inode = inode_reader.read_inode(sub_ino)
    assert sub_inode is not None
    sub_extents, _, _ = inode_reader.resolve_data_extents(sub_inode)
    sub_off = sub_extents[0][0]
    # Insert "loop" -> EXT4_ROOT_INO right after ".." (offset 24)
    # Shift nothing: overwrite entry at offset 24? Better: append into tail of ".." if active
    # Actually root->Sub has '.', '..', then slack/active. Put cyclic entry at offset 24 if empty,
    # or split last active entry's rec_len. Walk sub_off to find last active entry.
    pos = 0
    last_pos = 0
    last_actual = 0
    while pos + 8 <= 4096:
        ino, rec_len, nlen, _ft = struct.unpack_from("<IHBB", raw, sub_off + pos)
        if rec_len < 8:
            break
        if ino != 0:
            last_pos = pos
            last_actual = ((8 + nlen + 3) // 4) * 4
        if pos + rec_len >= 4096:
            break
        pos += rec_len

    # Place cyclic entry right at the end of sub_off block (offset 4096 - 16)
    cyc_pos = 4096 - 16
    if last_pos + last_actual < cyc_pos:
        struct.pack_into("<H", raw, sub_off + last_pos + 4, cyc_pos - last_pos)
        struct.pack_into("<IHBB", raw, sub_off + cyc_pos, EXT4_ROOT_INO, 16, 4, EXT4_FT_DIR)
        raw[sub_off + cyc_pos + 8 : sub_off + cyc_pos + 12] = b"loop"

    mem_cyc = MemoryBlockDevice(bytes(raw))
    walker = Ext4DirectoryWalker(mem_cyc, sb, inode_reader, max_entries=100)
    entries = list(walker.walk_all_entries())
    assert {e.entry.name for e in entries} == {"a.txt", "b.txt"}

    # Verify max_entries cap
    capped_walker = Ext4DirectoryWalker(mem_cyc, sb, inode_reader, max_entries=2)
    capped_entries = list(capped_walker.walk_all_entries())
    assert len(capped_entries) <= 2


def test_ext4_wiring_triage_lost_scanner_coordinator_cli_and_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify ext4 integration across triage, LostVolumeScanner, ScanCoordinator, CLI, Report."""
    from recoverx.cli import main

    png_data = create_minimal_png()

    # 1. Whole-disk ext4: triage + ScanCoordinator + CLI scan/recover
    builder = SyntheticExt4Builder(volume_label="CLI_EXT4", block_size=4096)
    builder.add_file("ext4_deleted.png", png_data, is_deleted=True)
    manifest = builder.build(tmp_path / "whole_ext4.img")

    with DiskImageReader(manifest.image_path) as reader:
        triage = DeviceTriageService().triage_device(reader)
        assert triage.status == DeviceTriageStatus.SUPPORTED_FILESYSTEM
        assert triage.can_scan is True

        coord_res = ScanCoordinator().coordinate_scan(reader, enable_carving=False)
        assert coord_res.carving_executed is False
        assert len(coord_res.candidates) == 1
        assert coord_res.candidates[0].filename == "ext4_deleted.png"
        assert coord_res.candidates[0].status == CandidateStatus.STRUCTURE_VALIDATED
        assert coord_res.candidates[0].source_method == RecoverySourceMethod.METADATA

    # CLI scan
    rc_scan = main(["scan", str(manifest.image_path), "--no-carve", "--json"])
    assert rc_scan == 0
    scan_json = json.loads(capsys.readouterr().out)
    assert len(scan_json) == 1
    assert scan_json[0]["filename"] == "ext4_deleted.png"
    assert scan_json[0]["status"] == "Structure validated"

    # CLI recover
    dest_dir = tmp_path / "cli_ext4_out"
    dest_dir.mkdir()
    rc_rec = main(["recover", str(manifest.image_path), str(dest_dir), "--no-carve", "--json"])
    assert rc_rec == 0
    rec_json = json.loads(capsys.readouterr().out)
    assert len(rec_json) == 1
    assert rec_json[0]["status"] == "success"
    assert (dest_dir / "ext4_deleted.png").read_bytes() == png_data

    # 2. Lost-volume ext4 embedded at sector 2048 (unpartitioned MBR/GPT wiped)
    lost_builder = SyntheticExt4Builder(
        volume_label="LOST_EXT4",
        block_size=4096,
        volume_offset_sectors=2048,
    )
    lost_builder.add_file("lost_photo.png", png_data, is_deleted=True)
    lost_manifest = lost_builder.build(tmp_path / "lost_ext4.img")

    with DiskImageReader(lost_manifest.image_path) as reader:
        vol_cands = LostVolumeScanner.scan(reader, step_sectors=8)
        assert len(vol_cands) == 1
        assert vol_cands[0].start_sector == 2048
        assert vol_cands[0].filesystem_type == FileSystemType.EXT4
        assert vol_cands[0].is_backup_structure is False

        coord_lost = ScanCoordinator().coordinate_scan(reader, enable_carving=False)
        assert len(coord_lost.candidates) == 1
        lost_cand = coord_lost.candidates[0]
        assert lost_cand.filename == "lost_photo.png"
        assert lost_cand.source_offset >= 2048 * 512

        # Extract from rebased whole-disk offset via RecoveryService
        lost_out = tmp_path / "lost_out"
        lost_out.mkdir()
        rec_svc = RecoveryService(resolver=FakeVolumeIdentityResolver())
        res = rec_svc.recover_candidates(reader, lost_out, [lost_cand])
        assert len(res) == 1
        assert res[0].is_successful and res[0].hash_verified
        assert (lost_out / "lost_photo.png").read_bytes() == png_data

    # 3. LostVolumeScanner backup superblock reconstruction (when primary wiped at sector 2048)
    bk_builder = SyntheticExt4Builder(
        volume_label="LOST_BK",
        block_size=4096,
        volume_offset_sectors=2048,
        corrupt_primary_superblock=True,
    )
    bk_manifest = bk_builder.build(tmp_path / "lost_ext4_backup.img")
    with DiskImageReader(bk_manifest.image_path) as reader:
        bk_vols = LostVolumeScanner.scan(reader, step_sectors=1)
        assert len(bk_vols) == 1
        assert bk_vols[0].start_sector == 2048
        assert bk_vols[0].filesystem_type == FileSystemType.EXT4
        assert bk_vols[0].is_backup_structure is True

    # 4. ReportService includes ext4 in supported filesystems
    report_data = ForensicReportData(
        report_id="rep_ext4",
        session_id="sess_ext4",
        generated_at=1700000000.0,
        source_identity=DeviceIdentity(
            vendor="Test",
            product="Ext4Disk",
            serial="EXT4001",
            capacity_bytes=2 * 1024 * 1024,
            logical_sector_size=512,
            physical_sector_size=512,
            disk_identifier="0x11223344",
            sector0_hash="0" * 64,
        ),
        triage_result=DeviceTriageResult(
            status=DeviceTriageStatus.SUPPORTED_FILESYSTEM,
            explanation="ext4 detected",
            recommended_action="Scan",
            can_scan=True,
            recommend_imaging=False,
        ),
        partitions=[],
        candidates=[],
        recovery_results=[],
        scan_duration_seconds=0.5,
        carving_executed=False,
    )
    rep_svc = ReportService()
    json_rep = rep_svc.export_json(report_data, tmp_path / "rep.json")
    html_rep = rep_svc.export_html(report_data, tmp_path / "rep.html")
    assert (
        "ext4"
        in json.loads(json_rep.read_text(encoding="utf-8"))["scan_summary"]["supported_filesystems"]
    )
    assert "ext4" in html_rep.read_text(encoding="utf-8")
