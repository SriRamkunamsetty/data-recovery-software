# RecoverX System Architecture

RecoverX is architected with a strict downward dependency hierarchy conforming to Clean Architecture and forensic software engineering principles.

```mermaid
flowchart TD
    subgraph Presentation ["Presentation Layer (PySide6)"]
        UI_MW[MainWindow & Navigation Sidebar]
        UI_Pages[Dashboard, Devices, Disk Imaging, Scan Config, Progress, Results, Reports, Settings]
        UI_Workers[ScanWorker, ImagingWorker, RecoveryWorker]
        UI_Preview[FilePreviewDialog & Out-of-Process PreviewSandbox]
    end

    subgraph AppServices ["Application Services Layer"]
        SVC_Tri[DeviceTriageService]
        SVC_Scan[ScanCoordinator]
        SVC_Img[DiskImagingService]
        SVC_Rec[RecoveryService]
        SVC_Rep[ReportService]
        SVC_Job[JobManager]
        SVC_Sess[SessionService]
    end

    subgraph DomainEngines ["Domain Models & Recovery Engines"]
        DOM_Models[StorageDevice, RecoveryCandidate, ScanSession, RecoveryResult]
        ENG_Part[MBR, GPT & LostVolumeScanner]
        ENG_FS[FAT12/16/32, exFAT & NTFS Parsers]
        ENG_Carve[CarvingScanner, BiFragmentReassembler & 12 Format Validators]
    end

    subgraph Infrastructure ["Infrastructure Layer"]
        INF_Dev[ReadOnlyBlockDevice, MemoryBlockDevice, SegmentedBlockDevice]
        INF_Img[DiskImageReader (Raw & Fixed VHD)]
        INF_Win32[WindowsRawDeviceReader & Audited Win32 Allowlist]
        INF_IPC[NamedPipeClient & ElevatedReadHelperService (RXH2)]
        INF_Res[WindowsVolumeIdentityResolver & Separation Guards]
        INF_IO[RecoveryDestinationWriter & SQLite v4 Repositories]
    end

    UI_Pages --> UI_Workers
    UI_Workers --> SVC_Scan
    UI_Workers --> SVC_Img
    UI_Workers --> SVC_Rec
    UI_Preview --> INF_Dev

    SVC_Scan --> ENG_FS
    SVC_Scan --> ENG_Carve
    SVC_Scan --> ENG_Part
    SVC_Scan --> INF_Dev
    SVC_Rec --> INF_IO
    SVC_Rec --> INF_Res
    SVC_Tri --> INF_Dev
    SVC_Sess --> INF_IO

    ENG_FS --> INF_Dev
    ENG_Carve --> INF_Dev
    ENG_Part --> INF_Dev
```

---

## 1. Architectural Layers and Responsibilities

### A. Presentation Layer (`src/recoverx/presentation/`)
- **Technology:** PySide6 (Qt 6.12 for Python) running with per-monitor high-DPI scaling and live dark/light palette tokens (`presentation/design/`).
- **Pages:** `DashboardPage`, `DeviceSelectionPage`, `DiskImagingPage`, `ScanConfigurationPage`, `ScanProgressPage`, `RecoveryResultsPage`, `RecoveryReportPage`, `SettingsPage`.
- **Threading Model:** The UI thread runs the Qt event loop (`QApplication`) and never touches disk hardware or performs I/O directly.
  - Long-running operations (device triage, scanning, imaging, recovery) run in dedicated `QThread` instances or async helpers (`presentation/async_util.py`, `presentation/workers.py`).
  - Progress updates and candidate discoveries are dispatched via Qt Signals and queued slots.
- **Untrusted Preview Isolation:**
  - Files recovered from damaged or untrusted media may contain exploits or malformed chunks.
  - All preview decoding executes in an isolated worker subprocess (`recoverx.presentation.preview.worker`) managed by `PreviewSandbox`.
  - The worker subprocess runs with a stripped `TEMP`-isolated environment, a `10 MiB` input cap, an `8 MiB` stdout cap, `4096px` thumbnail downscaling, pre-decode `QImageReader` dimension/allocation bomb checks (`16,384 px` / `32M` pixels / `64 MiB`), and a `5.0s` timeout (`AppConfig.preview_timeout_seconds`). On Windows it runs inside a Win32 Job Object (`256 MiB` memory limit, `ActiveProcessLimit=1`, `BasicUIRestrictions`, kill-on-close); on POSIX it enforces `RLIMIT_AS`.
  - Only real decoded preview success inside `PreviewSandbox` assigns `CandidateStatus.PREVIEW_VALIDATED` (enforced by `tests/safety/test_status_model_safety.py`).

### B. Application Services Layer (`src/recoverx/services/`)
- **`ScanCoordinator`:** Orchestrates the 10-step recovery pipeline:
  1. Device identity & triage inspection (`DeviceTriageService` — blocks BitLocker `-FVE-FS-` and recommends imaging when read errors exist).
  2. Partition analysis (MBR/EBR chain + primary/backup GPT CRC32 validation).
  3. Lost volume detection (`LostVolumeScanner` across FAT/exFAT/NTFS/ext4).
  4. Filesystem metadata recovery (FAT12/16/32, exFAT, NTFS including `LZNT1`, read-only ext4, and orphaned scan fallbacks).
  5. Optional signature carving (`CarvingScanner` with parallel read-ahead and optional `BiFragmentReassembler`).
  6. Deduplication & status/allocation reconciliation (prioritizing metadata entries and preserving `AllocationState`).
- **`DiskImagingService`:** Implements 3-pass ddrescue-style acquisition (`copy`, `trim`, `scrape`) with `RangeStatusMap`, `.map`/`.badsectors.json` checkpoints, resume identity verification, and destination capacity / FAT32 4 GiB pre-checks.
- **`RecoveryService` & `RecoveryDestinationWriter`:** Manages safe extraction to a separate physical disk with atomic `.recoverx_tmp_*.part` staging, `os.fsync()`, independent disk re-read SHA-256 verification prior to `os.replace`, 22 Windows reserved name sanitization, and collision resolution.
- **`JobManager` & `SessionService`:** Prevents concurrent conflicting operations on the same physical device or destination path and persists session state in WAL SQLite (`LATEST_SCHEMA_VERSION = 5`).

### C. Domain Models & Recovery Engines (`src/recoverx/domain/`, `src/recoverx/filesystems/`, `src/recoverx/carving/`)
- **Factual Domain Models:**
  - `RecoveryCandidate`: Immutable dataclass assigning factual `CandidateStatus` values (`METADATA_RECOVERED`, `SIGNATURE_MATCHED`, `STRUCTURE_VALIDATED`, `PREVIEW_VALIDATED`, `PARTIALLY_READABLE`, `TRUNCATED`, `UNVERIFIED`, `RECOVERY_FAILED`) and tracking `AllocationState` in a separate field.
  - `StorageDevice` / `DeviceIdentity`: Captures vendor, product, serial number, sector 0 SHA-256 hash, removable flag, and triage status (reporting `"Unknown"` if unreadable).
- **Filesystem Parsers:**
  - `FatFileSystem`: FAT12, FAT16, and FAT32 boot sector (with sector-6 backup fallback), BPB, 12/16/32-bit FAT table, LFN checksum reassembly, contiguous unallocated check, and orphaned directory-cluster scan fallback.
  - `ExFatFileSystem`: exFAT VBR, backup VBR (sectors 12–23), entry-set checksums, Allocation Bitmap checks, `NoFatChain`/FAT-chain recovery, and orphaned entry-set scan fallback.
  - `NtfsFileSystem`: Primary and backup boot sectors, Update Sequence (Fixup) verification, MFT record parsing, resident streams, non-resident data-run decoding (relative signed cluster deltas), `LZNT1` compressed stream decompression (`src/recoverx/filesystems/ntfs/lznt1.py`), `$Bitmap` / `$MFTMirr` / `FILE` signature scan fallback, and explicit refusal of EFS-encrypted streams as `Unverified` / `Unrecoverable`.
  - `Ext4FileSystem`: Read-only superblock (`+1024` + backup group fallback), 32/64-byte group descriptors, block bitmap checks, extent tree + legacy direct/indirect blocks, directory tree traversal, and unzeroed deleted slack entry recovery.
- **Carving Engine:**
  - Sliding-window `CarvingScanner` with overlap buffers, optional concurrent validation workers + bounded read-ahead queue (`_ThreadSafeDeviceProxy`), and `BiFragmentReassembler` (`SegmentedBlockDevice`) for single-gap JPEG and MP4/MOV recovery.
  - **12 format validators** registered in `SignatureRegistry.default_registry()`: `7Z`, `BMP`, `GIF`, `JPEG`, `MP3` (ID3v2 + raw headerless MPEG frames), `MP4` (ISOBMFF: MP4, MOV, M4A, HEIC, AVIF, CR3), `PDF`, `PNG`, `RAW` (TIFF/CR2/NEF/ARW/DNG), `SQLite`, `WAV` (RIFF: WAV, AVI, WEBP), and `ZIP/Office` (ZIP, OOXML DOCX/XLSX/PPTX/VSDX/XPS, ODF ODT/ODS/ODP, EPUB).

### D. Infrastructure Layer (`src/recoverx/infrastructure/`)
- **Read-Only Storage Contract (`ReadOnlyBlockDevice`):**
  - Exposes `identity`, `device_info`, `size_bytes`, `logical_sector_size`, `read_at(offset, length)`, and `close()` — zero write, format, or repair methods.
  - `DiskImageReader` supports raw `.img`/`.raw`/`.dd`/`.bin` images, fixed `.vhd` (`conectix` type 2), dynamic `.vhd` (`cxsparse` type 3 BAT), and read-only `.e01` (`EVF` v1 zlib multi-segment containers), rejecting differencing VHD chains and unsupported `Ex01` containers cleanly.
- **Hardware Access (`WindowsRawDeviceReader`):**
  - Audited `ctypes` bindings to Windows `kernel32.dll` enforcing the allowlist in `docs/WIN32_ALLOWLIST.md` (`GENERIC_READ`, `FILE_SHARE_READ | FILE_SHARE_WRITE`, `OPEN_EXISTING`, approved read-only IOCTLs), refusing active OS/boot/pagefile disks, and requiring explicit confirmation for fixed disks.
- **Elevated Read Helper (`ElevatedReadHelperService` & `NamedPipeClient`):**
  - Runs via UAC `runas` only when elevated hardware handles are required.
  - Uses pure binary `RXH2` framing over a private random 128-bit pipe (`\\.\pipe\rxh2_<random>`) with `FILE_FLAG_FIRST_PIPE_INSTANCE`, `PIPE_REJECT_REMOTE_CLIENTS`, caller SID DACL + `GetNamedPipeClientProcessId` verification, HMAC-SHA256 `AUTH`, identity-re-enumerated `OPEN` (never accepts raw device paths), 1 MiB read caps, parent/idle watchdogs, and non-blocking `CancelIoEx`.
- **Identity & Separation Resolver (`WindowsVolumeIdentityResolver`):**
  - Uses `IOCTL_STORAGE_GET_DEVICE_NUMBER` and `IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS` to map volume paths to physical disk numbers and enforce `CLAUDE.md` Rules 2 & 3 on both destination and `work_directory`.

---

## 2. Security and Reliability Invariants

1. **Read-Only Invariant:** Hardware readers never open handles with `GENERIC_WRITE`. No write IOCTLs (`FSCTL_LOCK_VOLUME`, `FSCTL_DISMOUNT_VOLUME`) are ever issued.
2. **Strict Destination Separation:** Destructive in-place writes are impossible. Both output directories and `work_directory` (`%LOCALAPPDATA%\RecoverX` by default) must reside on a completely separate physical disk.
3. **Least Privilege Execution:** The GUI and carver run at standard user level (`asInvoker`). Elevation is localized to the small, audited `RXH2` read helper service.
4. **Resilience to Device Disconnection:** Hardware removal during reads triggers `DeviceDisconnectedError` without crashing the application or hanging threads.
