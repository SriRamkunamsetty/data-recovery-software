"""Single source of truth for the capability labels shown in the UI.

Reads status ratings directly from docs/CAPABILITIES.md (CLAUDE.md Rule 10)
so the desktop UI never disagrees with documentation.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from recoverx.carving.registry import SignatureRegistry


def _default_capabilities_path() -> Path:
    """Locate docs/CAPABILITIES.md across frozen PyInstaller bundles and source trees."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(str(meipass)) / "docs" / "CAPABILITIES.md"
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parents[3] / "docs" / "CAPABILITIES.md"


_DOCS_CAPABILITIES_PATH = _default_capabilities_path()

_STATUS_TO_TONE: dict[str, str] = {
    "Supported": "ok",
    "Partial": "warn",
    "Detection only": "warn",
    "Not supported": "bad",
    "Command line": "primary",
}


def load_markdown_capabilities(path: Path | None = None) -> dict[str, str]:
    """Parse `<feature name> -> <status>` rows from docs/CAPABILITIES.md tables."""
    target = path or _DOCS_CAPABILITIES_PATH
    if not target.exists():
        target = _default_capabilities_path()
    if not target.exists():
        return {}

    parsed: dict[str, str] = {}
    row_re = re.compile(r"^\|\s*\*\*([^*]+)\*\*\s*\|\s*\*\*([^*]+)\*\*\s*\|")
    for line in target.read_text(encoding="utf-8").splitlines():
        match = row_re.match(line.strip())
        if match:
            feature = match.group(1).strip()
            status = match.group(2).strip()
            parsed[feature] = status
    return parsed


def capability_rows() -> list[tuple[str, str, str, str]]:
    """Return (name, detail, label, tone) rows synchronized with docs/CAPABILITIES.md."""
    caps = load_markdown_capabilities()
    formats = sorted({s.format_name for s in SignatureRegistry.default_registry().signatures})

    def _status(key: str, default: str = "Partial") -> tuple[str, str]:
        label = caps.get(key, default)
        return label, _STATUS_TO_TONE.get(label, "warn")

    fat_lbl, fat_tone = _status("FAT12 / FAT16 / FAT32")
    exfat_lbl, exfat_tone = _status("exFAT")
    ntfs_lbl, ntfs_tone = _status("NTFS")
    ext4_lbl, ext4_tone = _status("ext4")
    apfs_lbl, apfs_tone = _status("APFS / Btrfs", "Not supported")
    carve_core_lbl, carve_core_tone = _status("Signature Carving (Core Verified)", "Supported")
    carve_lbl, carve_tone = _status("Signature Carving")
    part_lbl, part_tone = _status("Partitions & Lost Volumes")
    storage_lbl, storage_tone = _status("Read-Only Storage")
    img_lbl, img_tone = _status("Disk Imaging")
    dest_lbl, dest_tone = _status("Destination & Path Safety", "Supported")
    preview_lbl, preview_tone = _status("Sandboxed File Preview", "Supported")
    win_lbl, win_tone = _status("Windows Raw Disk Access")
    helper_lbl, helper_tone = _status("Elevated Read Helper")
    enc_lbl, enc_tone = _status("Encrypted Volumes (BitLocker)")
    e01_lbl, e01_tone = _status("E01 Forensic Images")

    return [
        (
            "FAT12/16/32 recovery",
            "Deleted entries, long names, cluster-chain & directory-cluster scans",
            fat_lbl,
            fat_tone,
        ),
        (
            "exFAT recovery",
            "Entry-set checksums, allocation bitmap, orphaned entry-set scans",
            exfat_lbl,
            exfat_tone,
        ),
        (
            "NTFS recovery",
            "MFT records, resident & multi-run streams, LZNT1 decompression, EFS refusal",
            ntfs_lbl,
            ntfs_tone,
        ),
        (
            "ext4 recovery",
            "Superblock/backup fallback, extent trees & direct/indirect blocks, slack entries",
            ext4_lbl,
            ext4_tone,
        ),
        (
            "APFS / Btrfs recovery",
            "Not implemented for filesystem metadata recovery",
            apfs_lbl,
            apfs_tone,
        ),
        (
            "Signature carving (14 core formats)",
            "External-oracle verified: JPG, PNG, BMP, GIF, WEBP, TIF, PDF, "
            "MP4, MOV, AVI, WAV, MP3, ZIP, SQLite",
            carve_core_lbl,
            carve_core_tone,
        ),
        (
            "Signature carving",
            f"{len(formats)} validators (7z/AVIF/CR3/ODT/MP3/WEBP), parallel + bi-fragment",
            carve_lbl,
            carve_tone,
        ),
        (
            "Partitions and lost volumes",
            "MBR, GPT CRC/backup recovery, lost volume sweep (FAT/exFAT/NTFS/ext4)",
            part_lbl,
            part_tone,
        ),
        (
            "Read-only storage",
            "Raw .img/.dd/.raw, fixed & dynamic .vhd, read-only .e01 (EVF v1)",
            storage_lbl,
            storage_tone,
        ),
        (
            "Destination & path safety",
            "Volume/disk separation, reserved-name sanitization, disk re-read SHA-256",
            dest_lbl,
            dest_tone,
        ),
        (
            "Sandboxed file preview",
            "Win32 Job Object / RLIMIT isolation, 10 MiB / 5.0s caps, QImageReader checks",
            preview_lbl,
            preview_tone,
        ),
        (
            "Disk imaging",
            "DiskImagingPage GUI + recoverx image CLI (3-pass copy/trim/scrape)",
            img_lbl,
            img_tone,
        ),
        (
            "Windows Raw Disk Access",
            "Allowlist guards + OS/fixed-disk refusal; physical USB run pending",
            win_lbl,
            win_tone,
        ),
        (
            "Elevated Read Helper",
            "Binary RXH2 IPC, SID DACL, HMAC AUTH, non-blocking cancel; live UAC USB run pending",
            helper_lbl,
            helper_tone,
        ),
        ("Encrypted volumes", "Detected and reported; cannot be decrypted", enc_lbl, enc_tone),
        (
            "E01 forensic images",
            "Read-only EVF v1 (.E01-.E99) uncompressed & zlib segments + Adler-32 checks",
            e01_lbl,
            e01_tone,
        ),
    ]
