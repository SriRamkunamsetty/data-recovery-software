"""Single source of truth for the capability labels shown in the UI.

Keep in sync with docs/CAPABILITIES.md. A capability is only "Supported" once it has passed
independent-tool and real-device tests; until then the UI says "Beta".
"""

from __future__ import annotations

from recoverx.carving.registry import SignatureRegistry


def capability_rows() -> list[tuple[str, str, str, str]]:
    """Return (name, detail, label, tone) rows."""
    formats = sorted({s.format_name for s in SignatureRegistry.default_registry().signatures})
    return [
        (
            "FAT12/16/32 recovery",
            "Deleted entries, long names, cluster-chain checks",
            "Beta",
            "warn",
        ),
        ("exFAT recovery", "Entry-set checksums, allocation bitmap", "Beta", "warn"),
        ("NTFS recovery", "MFT records, deleted files, data runs", "Beta", "warn"),
        ("Signature carving", f"{len(formats)} formats: " + ", ".join(formats), "Available", "ok"),
        ("Partitions and lost volumes", "MBR, GPT, backup boot structures", "Available", "ok"),
        ("Disk imaging", "Command line only: recoverx image", "Command line", "primary"),
        (
            "Encrypted volumes",
            "Detected and reported; cannot be decrypted",
            "Detection only",
            "warn",
        ),
        ("E01 forensic images", "Not implemented", "Not supported", "bad"),
    ]
