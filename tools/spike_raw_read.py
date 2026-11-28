"""M3 Windows raw-read spike script (strictly read-only, refuses system/OS disks).

Usage (on Windows with disposable USB/SD media):
    python tools/spike_raw_read.py --disk 2 --sample-mib 16
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Windows raw disk spike (M3)")
    parser.add_argument("--disk", type=int, required=True, help="PhysicalDrive index (e.g. 2)")
    parser.add_argument(
        "--sample-mib", type=int, default=8, help="Sequential sample read size in MiB"
    )
    parser.add_argument(
        "--allow-fixed",
        action="store_true",
        help="Explicitly allow non-removable fixed disks (never allows OS/system disk)",
    )
    args = parser.parse_args()

    if os.name != "nt":
        print("M3 Windows raw-read spike requires Windows (os.name == 'nt').", file=sys.stderr)
        return 2

    from recoverx.infrastructure.storage.win32.discovery import WindowsDeviceEnumerator
    from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader
    from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver

    resolver = WindowsVolumeIdentityResolver()
    protected = resolver.get_protected_disk_numbers()
    print(f"Protected OS/system disk indices: {sorted(protected)}")

    disks = WindowsDeviceEnumerator().enumerate_devices()
    match = next((d for d in disks if d.physical_disk_number == args.disk), None)
    if match is None:
        print(f"PhysicalDrive{args.disk} not found in enumerated disks.", file=sys.stderr)
        return 1

    resolver.validate_source_disk_safety(
        disk_number=args.disk,
        is_removable=match.is_removable,
        allow_fixed=args.allow_fixed,
    )

    sample_bytes = max(4096, min(args.sample_mib * 1024 * 1024, match.capacity_bytes))
    with WindowsRawDeviceReader(match.device_path, physical_disk_number=args.disk) as dev:
        t0 = time.perf_counter()
        sec0 = dev.read_at(0, dev.logical_sector_size)
        dt_sec0 = time.perf_counter() - t0

        t1 = time.perf_counter()
        offset = 0
        chunk = 1024 * 1024
        read_total = 0
        while offset < sample_bytes:
            take = min(chunk, sample_bytes - offset)
            buf = dev.read_at(offset, take)
            read_total += len(buf)
            offset += len(buf)
            if len(buf) < take:
                break
        dt_seq = max(1e-6, time.perf_counter() - t1)

    mib_s = (read_total / (1024 * 1024)) / dt_seq
    print(f"Device: {match.device_path}")
    print(f"Vendor/Product: {match.vendor!r} / {match.product!r} (Serial: {match.serial!r})")
    print(f"Bus: {match.bus_type}, Removable: {match.is_removable}")
    print(f"Capacity: {match.capacity_bytes:,} B, Sector: {match.sector_size} B")
    print(f"Sector 0 MBR/VBR trailer: {sec0[-2:].hex()} ({dt_sec0 * 1000:.2f} ms)")
    print(f"Sequential read: {read_total:,} B in {dt_seq:.3f} s ({mib_s:.2f} MiB/s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
