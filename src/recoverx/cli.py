"""Command-line interface for RecoverX."""

import argparse
import json
import platform
import sys
from pathlib import Path
from typing import Any

from recoverx._version import __version__
from recoverx.carving.scanner import CarvingScanner
from recoverx.config import CollisionPolicy
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.imaging import ImagingConfig, ImagingProgress
from recoverx.domain.recovery import RecoveryResult
from recoverx.domain.scan import ScanProgress
from recoverx.filesystems.base import FileSystemParser
from recoverx.filesystems.exfat.parser import ExFatFileSystem
from recoverx.filesystems.fat.parser import FatFileSystem
from recoverx.filesystems.ntfs.parser import NtfsFileSystem
from recoverx.infrastructure.storage.base import DeviceAccessDeniedError, ReadOnlyBlockDevice
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import (
    FakeVolumeIdentityResolver,
    VolumeIdentityResolver,
)
from recoverx.infrastructure.storage.win32.helper.client import (
    NamedPipeClient,
    WindowsElevatedDeviceReader,
    launch_elevated_helper,
)
from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader
from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver
from recoverx.partitions.analyzer import PartitionAnalyzer
from recoverx.services.disk_imaging_service import DiskImagingService
from recoverx.services.recovery_service import RecoveryService


def _default_resolver() -> VolumeIdentityResolver:
    """Return the platform-appropriate volume identity resolver."""
    if platform.system() == "Windows":
        return WindowsVolumeIdentityResolver()
    return FakeVolumeIdentityResolver()


def _open_source_device(source: str) -> ReadOnlyBlockDevice:
    """Open either a disk image path or a Windows physical drive path."""
    if source.startswith("\\\\.\\"):
        drive_num: int | None = None
        if "PhysicalDrive" in source:
            suffix = source.split("PhysicalDrive", 1)[1]
            if suffix.isdigit():
                drive_num = int(suffix)
        try:
            return WindowsRawDeviceReader(device_path=source, physical_disk_number=drive_num)
        except DeviceAccessDeniedError:
            import uuid

            pipe_name = f"recoverx_read_helper_{uuid.uuid4().hex[:8]}"
            client = NamedPipeClient(pipe_name)
            if not client.connect(timeout_ms=500):
                launch_elevated_helper(pipe_name)
                client.connect_with_retry(timeout_ms=5000)
            return WindowsElevatedDeviceReader(
                pipe_client=client,
                device_path=source,
                physical_disk_number=drive_num,
                owns_client=True,
            )

    source_path = Path(source).resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"Source image not found: {source_path}")
    return DiskImageReader(source_path)


def _format_size(size_bytes: int) -> str:
    """Format byte size into human-readable string."""
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    val = float(size_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{size_bytes} B"


def _handle_scan(args: argparse.Namespace) -> int:
    """Handle `recoverx scan` command."""
    image_path = Path(args.image).resolve()
    if not image_path.exists():
        sys.stderr.write(f"Error: Disk image not found: {image_path}\n")
        return 1

    try:
        reader = DiskImageReader(image_path)
    except Exception as e:
        sys.stderr.write(f"Error opening disk image: {e}\n")
        return 1

    def progress_reporter(prog: ScanProgress) -> None:
        if not args.json:
            sys.stderr.write(
                f"\rScanning: {prog.progress_percent:.1f}% "
                f"({_format_size(prog.bytes_scanned)} / {_format_size(prog.total_bytes)}) | "
                f"Candidates: {prog.candidates_found} | Bad Sectors: {prog.bad_sectors_found}"
            )
            sys.stderr.flush()

    candidates: list[RecoveryCandidate] = []
    metadata_offsets: set[int] = set()

    with reader:
        # Step 1: Partition & Lost Volume Analysis
        part_result = PartitionAnalyzer.analyze(reader)
        volume_offsets: list[int] = []
        if part_result.volume_candidates:
            for vc in part_result.volume_candidates:
                volume_offsets.append(vc.start_offset_bytes)
        elif part_result.partitions:
            for p in part_result.partitions:
                volume_offsets.append(p.start_offset_bytes)
        else:
            volume_offsets.append(0)

        # Probe filesystem metadata across detected volumes
        fat_fs = FatFileSystem()
        exfat_fs = ExFatFileSystem()
        ntfs_fs = NtfsFileSystem()

        for base_offset in volume_offsets:
            fs_parser: FileSystemParser | None = None
            if fat_fs.detect(reader, base_offset=base_offset):
                fs_parser = fat_fs
            elif exfat_fs.detect(reader, base_offset=base_offset):
                fs_parser = exfat_fs
            elif ntfs_fs.detect(reader, base_offset=base_offset):
                fs_parser = ntfs_fs

            if fs_parser is not None:
                info = fs_parser.get_fs_info(reader, base_offset=base_offset)
                if info is not None and not args.json:
                    lbl = info.volume_label or "None"
                    sys.stderr.write(
                        f"Detected filesystem at offset {base_offset}: {info.fs_type.value} "
                        f"(Label: {lbl}, Clusters: {info.total_clusters})\n"
                    )
                meta_cands = fs_parser.recover_candidates(
                    reader,
                    base_offset=base_offset,
                    include_active=getattr(args, "include_active", False),
                )
                candidates.extend(meta_cands)
                for mc in meta_cands:
                    metadata_offsets.add(mc.source_offset)

        # Step 2: Carving Phase (optional or default)
        if not getattr(args, "no_carve", False):
            scanner = CarvingScanner(
                chunk_size_bytes=args.chunk_size,
                overlap_bytes=args.overlap,
                progress_callback=progress_reporter if not args.json else None,
            )
            carved = scanner.scan(reader)
            for c in carved:
                if c.source_offset not in metadata_offsets:
                    candidates.append(c)

    if not args.json:
        sys.stderr.write("\nScan complete.\n")

    if args.json:
        output_data: list[dict[str, Any]] = []
        for c in candidates:
            output_data.append(
                {
                    "id": c.candidate_id,
                    "filename": c.filename,
                    "relative_path": c.relative_path,
                    "extension": c.extension,
                    "size_bytes": c.size_bytes,
                    "source_offset": c.source_offset,
                    "status": c.status.value,
                    "sha256": c.sha256_hash,
                    "notes": c.notes,
                }
            )
        sys.stdout.write(json.dumps(output_data, indent=2) + "\n")
    else:
        sys.stdout.write(f"\nDiscovered {len(candidates)} candidate(s):\n")
        sys.stdout.write("-" * 80 + "\n")
        sys.stdout.write(
            f"{'Offset':<12} {'Extension':<10} {'Size':<12} {'Status':<22} {'Filename'}\n"
        )
        sys.stdout.write("-" * 80 + "\n")
        for c in candidates:
            sys.stdout.write(
                f"0x{c.source_offset:08X}   {c.extension:<10} {_format_size(c.size_bytes):<12} "
                f"{c.status.value:<22} {c.filename}\n"
            )
        sys.stdout.write("-" * 80 + "\n")

    return 0


def _handle_recover(args: argparse.Namespace) -> int:
    """Handle `recoverx recover` command."""
    image_path = Path(args.image).resolve()
    if not image_path.exists():
        sys.stderr.write(f"Error: Disk image not found: {image_path}\n")
        return 1

    dest_dir = Path(args.destination).resolve()

    try:
        reader = DiskImageReader(image_path)
    except Exception as e:
        sys.stderr.write(f"Error opening disk image: {e}\n")
        return 1

    # Map collision policy
    policy = CollisionPolicy.RENAME
    if args.collision_policy == "skip":
        policy = CollisionPolicy.SKIP
    elif args.collision_policy == "never_overwrite":
        policy = CollisionPolicy.OVERWRITE_NEVER

    # Step 1: Pre-validate destination directory separation before reading or scanning
    resolver = _default_resolver()
    from recoverx.services.destination_validator import validate_destination_directory

    try:
        validate_destination_directory(
            destination=dest_dir,
            source_device=reader,
            resolver=resolver,
        )
    except Exception as e:
        sys.stderr.write(f"Destination safety error: {e}\n")
        return 1

    service = RecoveryService(resolver=resolver)

    def progress_callback(
        curr: int, total: int, cand: RecoveryCandidate, res: RecoveryResult
    ) -> None:
        if not args.json:
            sys.stderr.write(
                f"\rRecovering [{curr}/{total}]: {cand.filename} -> {res.status} "
                f"({_format_size(res.bytes_written)})"
            )
            sys.stderr.flush()

    try:
        with reader:
            candidates: list[RecoveryCandidate] = []
            metadata_offsets: set[int] = set()

            part_result = PartitionAnalyzer.analyze(reader)
            volume_offsets: list[int] = []
            if part_result.volume_candidates:
                for vc in part_result.volume_candidates:
                    volume_offsets.append(vc.start_offset_bytes)
            elif part_result.partitions:
                for p in part_result.partitions:
                    volume_offsets.append(p.start_offset_bytes)
            else:
                volume_offsets.append(0)

            fat_fs = FatFileSystem()
            exfat_fs = ExFatFileSystem()
            ntfs_fs = NtfsFileSystem()

            for base_offset in volume_offsets:
                fs_parser: FileSystemParser | None = None
                if fat_fs.detect(reader, base_offset=base_offset):
                    fs_parser = fat_fs
                elif exfat_fs.detect(reader, base_offset=base_offset):
                    fs_parser = exfat_fs
                elif ntfs_fs.detect(reader, base_offset=base_offset):
                    fs_parser = ntfs_fs

                if fs_parser is not None:
                    info = fs_parser.get_fs_info(reader, base_offset=base_offset)
                    if info is not None and not args.json:
                        lbl = info.volume_label or "None"
                        sys.stderr.write(
                            f"Detected filesystem at offset {base_offset}: {info.fs_type.value} "
                            f"(Label: {lbl}, Clusters: {info.total_clusters})\n"
                        )
                    meta_cands = fs_parser.recover_candidates(
                        reader,
                        base_offset=base_offset,
                        include_active=getattr(args, "include_active", False),
                    )
                    candidates.extend(meta_cands)
                    for mc in meta_cands:
                        metadata_offsets.add(mc.source_offset)

            if not getattr(args, "no_carve", False):
                scanner = CarvingScanner(chunk_size_bytes=args.chunk_size)
                carved = scanner.scan(reader)
                for c in carved:
                    if c.source_offset not in metadata_offsets:
                        candidates.append(c)

            if not candidates:
                if args.json:
                    sys.stdout.write("[]\n")
                else:
                    sys.stdout.write("No recoverable candidates found in image.\n")
                return 0

            results = service.recover_candidates(
                device=reader,
                destination_directory=dest_dir,
                candidates=candidates,
                collision_policy=policy,
                progress_callback=progress_callback if not args.json else None,
            )
    except Exception as e:
        sys.stderr.write(f"\nError during recovery: {e}\n")
        return 1

    if not args.json:
        sys.stderr.write("\nRecovery operation complete.\n")

    if args.json:
        res_data: list[dict[str, Any]] = []
        for r in results:
            res_data.append(
                {
                    "candidate_id": r.candidate_id,
                    "destination_path": r.destination_path,
                    "bytes_written": r.bytes_written,
                    "status": r.status,
                    "hash_verified": r.hash_verified,
                    "error_message": r.error_message,
                }
            )
        sys.stdout.write(json.dumps(res_data, indent=2) + "\n")
    else:
        sys.stdout.write(f"\nRecovered {len(results)} file(s) to '{dest_dir}':\n")
        sys.stdout.write("-" * 80 + "\n")
        sys.stdout.write(f"{'Status':<18} {'Size':<12} {'Destination Path'}\n")
        sys.stdout.write("-" * 80 + "\n")
        for r in results:
            sys.stdout.write(
                f"{r.status:<18} {_format_size(r.bytes_written):<12} {r.destination_path}\n"
            )
        sys.stdout.write("-" * 80 + "\n")

    return 0


def _handle_partitions(args: argparse.Namespace) -> int:
    """Handle `recoverx partitions` command."""
    image_path = Path(args.image).resolve()
    if not image_path.exists():
        sys.stderr.write(f"Error: Disk image not found: {image_path}\n")
        return 1

    try:
        with DiskImageReader(image_path) as reader:
            result = PartitionAnalyzer.analyze(
                reader,
                force_lost_volume_scan=getattr(args, "scan_lost", False),
            )
    except Exception as e:
        sys.stderr.write(f"Error analyzing partitions: {e}\n")
        return 1

    if args.json:
        data = {
            "table_type": result.table_type.value,
            "gpt_health": result.gpt_health.value if result.gpt_health else None,
            "disk_identifier": result.disk_signature_or_guid,
            "partitions": [
                {
                    "number": p.partition_number,
                    "start_sector": p.start_sector,
                    "sector_count": p.sector_count,
                    "start_offset": p.start_offset_bytes,
                    "size_bytes": p.size_bytes,
                    "type": p.partition_type_or_guid,
                    "name": p.name,
                    "bootable": p.is_bootable,
                }
                for p in result.partitions
            ],
            "volume_candidates": [
                {
                    "start_sector": v.start_sector,
                    "sector_count": v.sector_count,
                    "start_offset": v.start_offset_bytes,
                    "size_bytes": v.size_bytes,
                    "filesystem": v.filesystem_type.value,
                    "source": v.detection_source,
                    "evidence": v.evidence,
                    "is_backup": v.is_backup_structure,
                }
                for v in result.volume_candidates
            ],
            "notes": result.notes,
        }
        sys.stdout.write(json.dumps(data, indent=2) + "\n")
    else:
        sys.stdout.write(f"Partition Scheme: {result.table_type.value}\n")
        if result.disk_signature_or_guid:
            sys.stdout.write(f"Disk Identifier : {result.disk_signature_or_guid}\n")
        if result.gpt_health:
            sys.stdout.write(f"GPT Health      : {result.gpt_health.value}\n")
        sys.stdout.write("\n")

        if result.partitions:
            sys.stdout.write(f"Discovered {len(result.partitions)} partition(s):\n")
            sys.stdout.write("-" * 80 + "\n")
            sys.stdout.write(
                f"{'#':<3} {'Start Sector':<14} {'Sectors':<12} {'Size':<12} "
                f"{'Type':<10} {'Name'}\n"
            )
            sys.stdout.write("-" * 80 + "\n")
            for p in result.partitions:
                sys.stdout.write(
                    f"{p.partition_number:<3} {p.start_sector:<14} {p.sector_count:<12} "
                    f"{_format_size(p.size_bytes):<12} {p.partition_type_or_guid:<10} {p.name}\n"
                )
            sys.stdout.write("-" * 80 + "\n\n")

        if result.volume_candidates:
            sys.stdout.write(f"Discovered {len(result.volume_candidates)} candidate volume(s):\n")
            sys.stdout.write("-" * 80 + "\n")
            sys.stdout.write(f"{'Start Sector':<14} {'Size':<12} {'Filesystem':<12} {'Source'}\n")
            sys.stdout.write("-" * 80 + "\n")
            for v in result.volume_candidates:
                sys.stdout.write(
                    f"{v.start_sector:<14} {_format_size(v.size_bytes):<12} "
                    f"{v.filesystem_type.value:<12} {v.detection_source}\n"
                )
            sys.stdout.write("-" * 80 + "\n")

    return 0


def _handle_image(args: argparse.Namespace) -> int:
    """Handle `recoverx image` command."""
    raw_source = str(args.source)
    is_physical = raw_source.startswith("\\\\.\\")
    source_path = Path(raw_source) if is_physical else Path(raw_source).resolve()
    if not is_physical and not source_path.exists():
        sys.stderr.write(f"Error: Source image not found: {source_path}\n")
        return 1

    dest_path = Path(args.destination).resolve()

    cfg = ImagingConfig(
        block_size_bytes=args.block_size,
        max_retries=args.retries,
        retry_delay_seconds=args.delay,
        enable_trim_pass=not args.no_trim,
        enable_scrape_pass=not args.no_scrape,
        compute_sha256=not args.no_hash,
    )

    def progress_callback(prog: ImagingProgress) -> None:
        if not args.json:
            sys.stderr.write(
                f"\r[{prog.phase.upper()}] {prog.progress_percent:.1f}% "
                f"({_format_size(prog.bytes_finished)} / {_format_size(prog.total_bytes)}) | "
                f"Bad: {_format_size(prog.bad_bytes)} | "
                f"Sec: {prog.current_sector} | Pass {prog.pass_number}"
            )
            sys.stderr.flush()

    resolver = _default_resolver()
    service = DiskImagingService(resolver=resolver)

    try:
        with _open_source_device(raw_source) as reader:
            res = service.acquire_image(
                source_device=reader,
                destination_image_path=dest_path,
                config=cfg,
                resume=args.resume,
                progress_callback=progress_callback if not args.json else None,
            )
    except Exception as e:
        sys.stderr.write(f"\nError during disk acquisition: {e}\n")
        return 1

    if not args.json:
        sys.stderr.write("\n\nAcquisition finished.\n")

    if args.json:
        out = {
            "image_path": str(res.image_path),
            "metadata_path": str(res.metadata_path),
            "map_path": str(res.map_path),
            "total_sectors": res.total_sectors,
            "finished_sectors": res.finished_sectors,
            "bad_sectors": res.bad_sectors,
            "is_complete": res.is_complete,
            "sha256": res.sha256_hash,
            "elapsed_seconds": res.elapsed_seconds,
            "notes": res.notes,
        }
        sys.stdout.write(json.dumps(out, indent=2) + "\n")
    else:
        sys.stdout.write(f"Destination Image : {res.image_path}\n")
        sys.stdout.write(f"Total Sectors     : {res.total_sectors}\n")
        sys.stdout.write(f"Finished Sectors  : {res.finished_sectors}\n")
        sys.stdout.write(f"Bad Sectors       : {res.bad_sectors}\n")
        status_str = "COMPLETE" if res.is_complete else "INCOMPLETE"
        sys.stdout.write(f"Acquisition Status: {status_str}\n")
        if res.sha256_hash:
            sys.stdout.write(f"SHA-256 Checksum  : {res.sha256_hash}\n")
        sys.stdout.write(f"Elapsed Time      : {res.elapsed_seconds:.2f}s\n")
        for note in res.notes:
            sys.stdout.write(f"Note: {note}\n")

    return 0


def main(argv: list[str] | None = None) -> int:
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        prog="recoverx",
        description="Forensic-grade, non-destructive data recovery application",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")

    # `scan` command
    scan_parser = subparsers.add_parser("scan", help="Scan disk image for recoverable files")
    scan_parser.add_argument("image", help="Path to raw disk image file")
    scan_parser.add_argument(
        "--json",
        action="store_true",
        help="Output candidate results as formatted JSON",
    )
    scan_parser.add_argument(
        "--chunk-size",
        type=int,
        default=1024 * 1024,
        help="Scanner chunk size in bytes (default: 1048576 / 1 MiB)",
    )
    scan_parser.add_argument(
        "--overlap",
        type=int,
        default=64 * 1024,
        help="Scanner chunk overlap in bytes (default: 65536 / 64 KiB)",
    )
    scan_parser.add_argument(
        "--no-carve",
        action="store_true",
        help="Skip raw carving phase (metadata only)",
    )
    scan_parser.add_argument(
        "--include-active",
        action="store_true",
        help="Include active non-deleted files in scan",
    )

    # `recover` command
    recover_parser = subparsers.add_parser(
        "recover", help="Recover files from disk image to a safe destination"
    )
    recover_parser.add_argument("image", help="Path to raw disk image file")
    recover_parser.add_argument("destination", help="Destination directory to save recovered files")
    recover_parser.add_argument(
        "--collision-policy",
        choices=["rename", "skip", "never_overwrite"],
        default="rename",
        help="Action when destination file already exists (default: rename)",
    )
    recover_parser.add_argument(
        "--json",
        action="store_true",
        help="Output recovery results as formatted JSON",
    )
    recover_parser.add_argument(
        "--chunk-size",
        type=int,
        default=1024 * 1024,
        help="Scanner chunk size in bytes (default: 1048576 / 1 MiB)",
    )
    recover_parser.add_argument(
        "--no-carve",
        action="store_true",
        help="Skip raw carving phase (metadata only)",
    )
    recover_parser.add_argument(
        "--include-active",
        action="store_true",
        help="Include active non-deleted files in recovery",
    )

    # `partitions` command
    part_parser = subparsers.add_parser(
        "partitions", help="Analyze MBR/GPT partition tables and scan for lost volumes"
    )
    part_parser.add_argument("image", help="Path to raw disk image file")
    part_parser.add_argument(
        "--json",
        action="store_true",
        help="Output partition and volume analysis as formatted JSON",
    )
    part_parser.add_argument(
        "--scan-lost",
        action="store_true",
        help="Force deep boot-sector sweep to discover lost/orphaned volumes",
    )

    # `image` command
    img_parser = subparsers.add_parser(
        "image", help="Acquire a multi-pass raw disk image with bad sector mapping"
    )
    img_parser.add_argument("source", help="Source disk image or block device path")
    img_parser.add_argument("destination", help="Destination path for raw image file (.raw/.img)")
    img_parser.add_argument(
        "--block-size",
        type=int,
        default=64 * 1024,
        help="Copy pass read block size in bytes (default: 65536 / 64 KiB)",
    )
    img_parser.add_argument(
        "--retries",
        type=int,
        default=0,
        help="Max retries for scraping unreadable sectors (default: 0)",
    )
    img_parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="Delay in seconds between scrape retries (default: 0.0)",
    )
    img_parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume an interrupted imaging session from its mapfile",
    )
    img_parser.add_argument(
        "--no-trim",
        action="store_true",
        help="Skip trim pass (do not edge-trim failed blocks)",
    )
    img_parser.add_argument(
        "--no-scrape",
        action="store_true",
        help="Skip scrape pass (do not retry untried sectors)",
    )
    img_parser.add_argument(
        "--no-hash",
        action="store_true",
        help="Skip SHA-256 computation of destination image",
    )
    img_parser.add_argument(
        "--json",
        action="store_true",
        help="Output acquisition results as formatted JSON",
    )

    subparsers.add_parser("gui", help="Launch the RecoverX desktop graphical user interface")

    # Subcommand: preview-worker (used by out-of-process preview sandbox)
    worker_parser = subparsers.add_parser("preview-worker", help=argparse.SUPPRESS)
    worker_parser.add_argument("--ext", default="bin", help="File extension")
    worker_parser.add_argument("--max-dim", type=int, default=4096, help="Max image dimension")

    # Subcommand: helper (used by elevated named pipe helper service)
    helper_parser = subparsers.add_parser("helper", help=argparse.SUPPRESS)
    helper_parser.add_argument(
        "--pipe-name", default="recoverx_read_helper_default", help="Named pipe name"
    )

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.command == "scan":
        return _handle_scan(args)
    if args.command == "recover":
        return _handle_recover(args)
    if args.command == "partitions":
        return _handle_partitions(args)
    if args.command == "image":
        return _handle_image(args)
    if args.command == "gui":
        from recoverx.presentation.app import main as gui_main

        return gui_main()
    if args.command == "preview-worker":
        from recoverx.presentation.preview.worker import main as worker_main

        worker_args = [f"--ext={args.ext}", f"--max-dim={args.max_dim}"]
        return worker_main(worker_args)
    if args.command == "helper":
        from recoverx.infrastructure.storage.win32.helper.service import main as helper_main

        helper_main()
        return 0

    if args.command is None:
        if argv is not None:
            parser.print_help()
            return 0
        if sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
            parser.print_help()
            return 0
        try:
            from recoverx.presentation.app import main as gui_main

            return gui_main()
        except Exception:
            parser.print_help()
            return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
