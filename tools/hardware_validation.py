"""M19 Windows hardware validation harness for disposable USB/SD media.

Strictly read-only. Requires explicit `--i-confirm-disposable-media` flag and
refuses OS/system disks unconditionally.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def main() -> int:
    parser = argparse.ArgumentParser(description="RecoverX Windows hardware validation (M19)")
    parser.add_argument("--disk", type=int, required=True, help="Disposable PhysicalDrive index")
    parser.add_argument(
        "--i-confirm-disposable-media",
        action="store_true",
        help="Required explicit acknowledgement that target is non-system disposable test media",
    )
    parser.add_argument(
        "--allow-fixed-disk",
        action="store_true",
        help="Explicitly allow non-removable non-USB fixed disk (never allows OS/system disk)",
    )
    parser.add_argument("--sample-mib", type=int, default=4, help="Bytes to hash-compare in MiB")
    args = parser.parse_args()

    if not args.i_confirm_disposable_media:
        print(
            "Refused: Pass --i-confirm-disposable-media to confirm target is "
            "disposable test media.",
            file=sys.stderr,
        )
        return 2

    if os.name != "nt":
        print("Hardware validation harness requires Windows (os.name == 'nt').", file=sys.stderr)
        return 2

    from recoverx.infrastructure.storage.win32.discovery import WindowsDeviceEnumerator
    from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader
    from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver
    from recoverx.services.device_triage_service import DeviceTriageService

    resolver = WindowsVolumeIdentityResolver()
    disks = WindowsDeviceEnumerator().enumerate_devices()
    match = next((d for d in disks if d.physical_disk_number == args.disk), None)
    if match is None:
        print(f"PhysicalDrive{args.disk} not found.", file=sys.stderr)
        return 1

    resolver.validate_source_disk_safety(
        disk_number=args.disk,
        is_removable=match.is_removable,
        allow_fixed=args.allow_fixed_disk,
    )

    triage_svc = DeviceTriageService()
    with WindowsRawDeviceReader(match.device_path, physical_disk_number=args.disk) as dev:
        triage = triage_svc.triage_device(dev)
        sample_len = max(0, min(args.sample_mib * 1024 * 1024, dev.size_bytes))
        chunk_size = 1024 * 1024

        def _hash_range(total_bytes: int) -> str:
            hasher = hashlib.sha256()
            offset = 0
            while offset < total_bytes:
                to_read = min(chunk_size, total_bytes - offset)
                hasher.update(dev.read_at(offset, to_read))
                offset += to_read
            return hasher.hexdigest()

        t0 = time.perf_counter()
        h1 = _hash_range(sample_len)
        h2 = _hash_range(sample_len)
        dt = time.perf_counter() - t0

    print(f"PhysicalDrive{args.disk}: triage={triage.status.value}")
    print(f"Volumes mapped to disk: {match.drive_letters}")
    print(f"Repeatability hash match ({sample_len:,} B): {h1 == h2} ({h1[:16]}...)")
    print(f"Read latency (2x {sample_len / (1024 * 1024):.2f} MiB): {dt * 1000:.2f} ms")
    return 0 if h1 == h2 else 1


if __name__ == "__main__":
    raise SystemExit(main())
