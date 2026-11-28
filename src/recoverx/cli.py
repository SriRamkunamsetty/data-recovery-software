"""Command-line interface for RecoverX."""

import argparse
import json
import platform
import sys
import time
from pathlib import Path
from typing import Any

from recoverx._version import __version__
from recoverx.config import AppConfig, CollisionPolicy
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import RecoverySourceMethod
from recoverx.domain.imaging import ImagingConfig, ImagingProgress
from recoverx.domain.recovery import RecoveryResult
from recoverx.domain.scan import ScanProgress
from recoverx.domain.session import DeviceTriageResult
from recoverx.infrastructure.persistence.db import DatabaseManager
from recoverx.infrastructure.storage.base import (
    DeviceAccessDeniedError,
    ReadOnlyBlockDevice,
    SystemSourceRefusedError,
)
from recoverx.infrastructure.storage.image import DiskImageReader
from recoverx.infrastructure.storage.resolver import (
    FakeVolumeIdentityResolver,
    VolumeIdentityResolver,
)
from recoverx.infrastructure.storage.win32.helper.client import (
    NamedPipeClient,
    WindowsElevatedDeviceReader,
    launch_elevated_helper,
    new_session_pipe_params,
)
from recoverx.infrastructure.storage.win32.reader import WindowsRawDeviceReader
from recoverx.infrastructure.storage.win32.resolver import WindowsVolumeIdentityResolver
from recoverx.partitions.analyzer import PartitionAnalyzer
from recoverx.services.destination_validator import validate_destination_directory
from recoverx.services.device_triage_service import DeviceTriageService
from recoverx.services.disk_imaging_service import DiskImagingService
from recoverx.services.recovery_service import RecoveryService
from recoverx.services.report_service import ForensicReportData, ReportService
from recoverx.services.scan_coordinator import (
    ScanCoordinator,
    ScanCoordinatorResult,
    ScanProgressCallback,
)
from recoverx.services.session_service import SessionService


def _default_resolver() -> VolumeIdentityResolver:
    """Return the platform-appropriate volume identity resolver."""
    if platform.system() == "Windows":
        return WindowsVolumeIdentityResolver()
    return FakeVolumeIdentityResolver()


def _open_source_device(source: str, allow_fixed: bool = False) -> ReadOnlyBlockDevice:
    """Open either a disk image path or a Windows physical drive path."""
    if source.startswith("\\\\.\\"):
        drive_num: int | None = None
        if "PhysicalDrive" in source:
            suffix = source.split("PhysicalDrive", 1)[1]
            if suffix.isdigit():
                drive_num = int(suffix)

        resolver = WindowsVolumeIdentityResolver()
        if drive_num is not None and drive_num in resolver.get_protected_disk_numbers():
            raise SystemSourceRefusedError(
                f"Refusing PhysicalDrive{drive_num}: it hosts the active Windows system, "
                "boot volume, or page file."
            )
        try:
            reader: ReadOnlyBlockDevice = WindowsRawDeviceReader(
                device_path=source, physical_disk_number=drive_num
            )
        except DeviceAccessDeniedError:
            pipe_name, secret, client_pid, client_sid = new_session_pipe_params()
            client = NamedPipeClient(pipe_name, session_secret=secret)
            proc_handle = launch_elevated_helper(
                pipe_name,
                session_secret=secret,
                client_pid=client_pid,
                client_sid=client_sid,
            )
            client.connect_with_retry(timeout_ms=5000)
            reader = WindowsElevatedDeviceReader(
                pipe_client=client,
                device_path=source,
                physical_disk_number=drive_num,
                allow_fixed=allow_fixed,
                owns_client=True,
                helper_process_handle=proc_handle,
            )

        try:
            resolver.validate_source_disk_safety(
                disk_number=reader.device_info.physical_disk_number,
                is_removable=reader.device_info.is_removable,
                allow_fixed=allow_fixed,
            )
        except Exception:
            reader.close()
            raise
        return reader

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


def _run_coordinated_scan(
    reader: ReadOnlyBlockDevice,
    args: argparse.Namespace,
    resolver: VolumeIdentityResolver,
    progress_callback: ScanProgressCallback | None = None,
) -> ScanCoordinatorResult:
    """Execute triage, optional wraparound/work-dir checks, and ScanCoordinator scan."""
    work_dir = getattr(args, "work_dir", None)
    if work_dir:
        resolver.verify_separation(reader, Path(work_dir).resolve(), role="work directory")

    if getattr(args, "check_wraparound", False):
        triage_service = DeviceTriageService()
        suspected, wrap_msg = triage_service.detect_capacity_wraparound(reader)
        if suspected:
            sys.stderr.write(f"WARNING: {wrap_msg}\n")
        elif not getattr(args, "json", False):
            sys.stderr.write(f"Wraparound check: {wrap_msg}\n")

    coordinator = ScanCoordinator()
    return coordinator.coordinate_scan(
        device=reader,
        enable_carving=not getattr(args, "no_carve", False),
        scan_lost_volumes=True,
        progress_callback=progress_callback,
        workers=max(1, int(getattr(args, "workers", 1))),
        enable_fragment_reassembly=bool(getattr(args, "fragment_reassembly", False)),
        allow_encrypted_carving=bool(getattr(args, "allow_encrypted_carving", False)),
        include_active=bool(getattr(args, "include_active", False)),
        chunk_size_bytes=int(getattr(args, "chunk_size", 1024 * 1024)),
        overlap_bytes=int(getattr(args, "overlap", 64 * 1024)),
    )


def _handle_scan(args: argparse.Namespace) -> int:
    """Handle `recoverx scan` command."""
    raw_source = str(args.source)

    def progress_reporter(prog: ScanProgress) -> None:
        if not args.json:
            sys.stderr.write(
                f"\rScanning [{prog.phase}]: {prog.progress_percent:.1f}% "
                f"({_format_size(prog.bytes_scanned)} / {_format_size(prog.total_bytes)}) | "
                f"Candidates: {prog.candidates_found} | Bad Sectors: {prog.bad_sectors_found}"
            )
            sys.stderr.flush()

    resolver = _default_resolver()
    try:
        with _open_source_device(
            raw_source, allow_fixed=bool(getattr(args, "allow_fixed_disk", False))
        ) as reader:
            scan_result = _run_coordinated_scan(
                reader,
                args,
                resolver=resolver,
                progress_callback=progress_reporter if not args.json else None,
            )
    except FileNotFoundError as e:
        sys.stderr.write(f"Error: Disk image not found: {e}\n")
        return 1
    except Exception as e:
        sys.stderr.write(f"Error during scan: {e}\n")
        return 1

    for warn in scan_result.warnings:
        sys.stderr.write(f"Warning: {warn}\n")

    if not scan_result.triage_result.can_scan and not scan_result.candidates:
        return 1

    candidates = scan_result.candidates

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
    raw_source = str(args.source)
    dest_dir = Path(args.destination).resolve()
    work_dir = Path(args.work_dir).resolve() if getattr(args, "work_dir", None) else None

    # Map collision policy
    policy = CollisionPolicy.RENAME
    if args.collision_policy == "skip":
        policy = CollisionPolicy.SKIP
    elif args.collision_policy == "never_overwrite":
        policy = CollisionPolicy.OVERWRITE_NEVER

    resolver = _default_resolver()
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
        with _open_source_device(
            raw_source, allow_fixed=bool(getattr(args, "allow_fixed_disk", False))
        ) as reader:
            try:
                validate_destination_directory(
                    destination=dest_dir,
                    source_device=reader,
                    resolver=resolver,
                    work_directory=work_dir,
                )
            except Exception as e:
                sys.stderr.write(f"Destination safety error: {e}\n")
                return 1

            scan_result = _run_coordinated_scan(reader, args, resolver=resolver)
            for warn in scan_result.warnings:
                sys.stderr.write(f"Warning: {warn}\n")

            if not scan_result.triage_result.can_scan and not scan_result.candidates:
                return 1

            candidates = scan_result.candidates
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
                work_directory=work_dir,
                progress_callback=progress_callback if not args.json else None,
            )
    except FileNotFoundError as e:
        sys.stderr.write(f"Error: Disk image not found: {e}\n")
        return 1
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
    raw_source = str(args.source)
    try:
        with _open_source_device(
            raw_source, allow_fixed=bool(getattr(args, "allow_fixed_disk", False))
        ) as reader:
            result = PartitionAnalyzer.analyze(
                reader,
                force_lost_volume_scan=getattr(args, "scan_lost", False),
            )
    except FileNotFoundError as e:
        sys.stderr.write(f"Error: Disk image not found: {e}\n")
        return 1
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
        with _open_source_device(
            raw_source, allow_fixed=bool(getattr(args, "allow_fixed_disk", False))
        ) as reader:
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


def _handle_report(args: argparse.Namespace) -> int:
    """Handle `recoverx report` command exporting JSON/HTML reports for a session."""
    db_path = (
        Path(args.db).resolve()
        if getattr(args, "db", None)
        else AppConfig().work_directory / "recoverx.db"
    )
    if not db_path.exists():
        sys.stderr.write(f"Error: Session database not found: {db_path}\n")
        return 1

    out_path = Path(args.out).resolve()
    fmt = str(getattr(args, "format", "auto")).lower()
    if fmt == "auto":
        fmt = "json" if out_path.suffix.lower() == ".json" else "html"

    db_manager = DatabaseManager(db_path)
    try:
        session_service = SessionService(db_manager=db_manager, resolver=_default_resolver())
        session = session_service.get_session(str(args.session_id))
        if session is None:
            sys.stderr.write(f"Error: Session not found: {args.session_id}\n")
            return 1

        candidates = session_service.candidate_repo.get_by_session(session.session_id)
        partitions = session_service.partition_repo.get_by_session(session.session_id)
        triage = DeviceTriageResult(
            status=session.triage_status,
            explanation=session.triage_notes or "Historical recovery session",
            recommended_action="Review candidate statuses and recovery outcomes.",
            can_scan=True,
            recommend_imaging=False,
        )
        report_data = ForensicReportData(
            report_id=f"rep_{session.session_id}_{int(time.time())}",
            session_id=session.session_id,
            generated_at=time.time(),
            source_identity=session.source_identity,
            triage_result=triage,
            partitions=partitions,
            candidates=candidates,
            recovery_results=[],
            scan_duration_seconds=max(0.0, session.updated_at - session.created_at),
            carving_executed=any(
                c.source_method in (RecoverySourceMethod.CARVING, RecoverySourceMethod.BOTH)
                for c in candidates
            ),
            app_version=__version__,
        )

        report_service = ReportService()
        if fmt == "json":
            written = report_service.export_json(report_data, out_path)
        else:
            written = report_service.export_html(report_data, out_path)
    finally:
        db_manager.close()

    if getattr(args, "json", False):
        sys.stdout.write(
            json.dumps(
                {
                    "session_id": args.session_id,
                    "format": fmt,
                    "output_path": str(written),
                },
                indent=2,
            )
            + "\n"
        )
    else:
        sys.stdout.write(f"Exported {fmt.upper()} forensic report to '{written}'.\n")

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
    scan_parser = subparsers.add_parser(
        "scan", help="Scan disk image or device for recoverable files"
    )
    scan_parser.add_argument("source", help="Path to raw disk image or block device")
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
    scan_parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of concurrent validation workers for carving (default: 1)",
    )
    scan_parser.add_argument(
        "--fragment-reassembly",
        action="store_true",
        help="Enable heuristic fragment reassembly during carving",
    )
    scan_parser.add_argument(
        "--allow-fixed-disk",
        action="store_true",
        help="Explicitly confirm opening a non-removable fixed disk as source",
    )
    scan_parser.add_argument(
        "--work-dir",
        default=None,
        help="Work directory to validate separation from source device",
    )
    scan_parser.add_argument(
        "--check-wraparound",
        action="store_true",
        help="Run read-only capacity wraparound check before scanning",
    )
    scan_parser.add_argument(
        "--allow-encrypted-carving",
        action="store_true",
        help="Allow scanning even when BitLocker encryption signature is detected",
    )

    # `recover` command
    recover_parser = subparsers.add_parser(
        "recover", help="Recover files from disk image or device to a safe destination"
    )
    recover_parser.add_argument("source", help="Path to raw disk image or block device")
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
        "--overlap",
        type=int,
        default=64 * 1024,
        help="Scanner chunk overlap in bytes (default: 65536 / 64 KiB)",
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
    recover_parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Number of concurrent validation workers for carving (default: 1)",
    )
    recover_parser.add_argument(
        "--fragment-reassembly",
        action="store_true",
        help="Enable heuristic fragment reassembly during carving",
    )
    recover_parser.add_argument(
        "--allow-fixed-disk",
        action="store_true",
        help="Explicitly confirm opening a non-removable fixed disk as source",
    )
    recover_parser.add_argument(
        "--work-dir",
        default=None,
        help="Work directory to validate separation from source device",
    )
    recover_parser.add_argument(
        "--check-wraparound",
        action="store_true",
        help="Run read-only capacity wraparound check before scanning",
    )
    recover_parser.add_argument(
        "--allow-encrypted-carving",
        action="store_true",
        help="Allow scanning even when BitLocker encryption signature is detected",
    )

    # `partitions` command
    part_parser = subparsers.add_parser(
        "partitions", help="Analyze MBR/GPT partition tables and scan for lost volumes"
    )
    part_parser.add_argument("source", help="Path to raw disk image or block device")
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
    part_parser.add_argument(
        "--allow-fixed-disk",
        action="store_true",
        help="Explicitly confirm opening a non-removable fixed disk as source",
    )

    # `report` command
    report_parser = subparsers.add_parser(
        "report", help="Export forensic recovery report (JSON or HTML) for a saved session"
    )
    report_parser.add_argument("--session-id", required=True, help="Session ID to report on")
    report_parser.add_argument("--out", required=True, help="Destination output report file path")
    report_parser.add_argument(
        "--format",
        choices=["auto", "json", "html"],
        default="auto",
        help="Output format (default: inferred from --out extension)",
    )
    report_parser.add_argument(
        "--db",
        default=None,
        help="Path to RecoverX SQLite session database",
    )
    report_parser.add_argument(
        "--json",
        action="store_true",
        help="Output report export summary as JSON to stdout",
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
    img_parser.add_argument(
        "--allow-fixed-disk",
        action="store_true",
        help="Explicitly confirm opening a non-removable fixed disk as source",
    )

    subparsers.add_parser("gui", help="Launch the RecoverX desktop graphical user interface")

    # Subcommand: preview-worker (used by out-of-process preview sandbox)
    worker_parser = subparsers.add_parser("preview-worker", help=argparse.SUPPRESS)
    worker_parser.add_argument("--ext", default="bin", help="File extension")
    worker_parser.add_argument("--max-dim", type=int, default=4096, help="Max image dimension")

    # Subcommand: helper (used by elevated named pipe helper service)
    helper_parser = subparsers.add_parser("helper", help=argparse.SUPPRESS)
    helper_parser.add_argument("--pipe-name", required=True, help="Random per-session pipe name")
    helper_parser.add_argument("--client-sid", default=None, help="GUI user SID")
    helper_parser.add_argument("--client-pid", type=int, default=None, help="GUI parent PID")
    helper_parser.add_argument("--secret-file", required=True, help="Session secret file path")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.command == "scan":
        return _handle_scan(args)
    if args.command == "recover":
        return _handle_recover(args)
    if args.command == "partitions":
        return _handle_partitions(args)
    if args.command == "image":
        return _handle_image(args)
    if args.command == "report":
        return _handle_report(args)
    if args.command == "gui":
        from recoverx.presentation.app import main as gui_main

        return gui_main()
    if args.command == "preview-worker":
        from recoverx.presentation.preview.worker import main as worker_main

        worker_args = [f"--ext={args.ext}", f"--max-dim={args.max_dim}"]
        return worker_main(worker_args)
    if args.command == "helper":
        from recoverx.infrastructure.storage.win32.helper.service import main as helper_main

        helper_argv = [f"--pipe-name={args.pipe_name}", f"--secret-file={args.secret_file}"]
        if args.client_sid:
            helper_argv.append(f"--client-sid={args.client_sid}")
        if args.client_pid is not None:
            helper_argv.append(f"--client-pid={args.client_pid}")
        helper_main(helper_argv)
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
