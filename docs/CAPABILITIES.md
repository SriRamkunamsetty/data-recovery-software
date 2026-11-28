# RecoverX: Capability Table and Recovery Limitations

This document is the single source of truth for capability labels across RecoverX documentation, `RECOVERY_LIMITATIONS.md`, and the desktop UI (`CLAUDE.md` Rule 10).

Labels strictly follow the tri-state rating:
- **Supported**: Every acceptance criterion—including safety guarantees, independent-tool or real-hardware oracle validation where applicable—has passed and is verified.
- **Partial**: Core logic, safety guards, and automated tests exist, but independent-tool Linux CI execution or live physical disposable USB/SD hardware validation still has documented gaps.
- **Not supported**: Feature interface or capability is absent or intentionally out of scope.

---

## 1. Filesystem Metadata Recovery

| Filesystem | Status | Capabilities & Verified Scope | Honest Limitations |
|---|---|---|---|
| **FAT12 / FAT16 / FAT32** | **Partial** | BPB parsing, FAT32 sector-6 backup fallback, 12/16/32-bit FAT unpacking, 28-bit cluster mask, LFN checksum reassembly, deleted `0xE5` detection, contiguous unallocated check, orphaned directory-cluster scan fallback, and `mkfs.fat`+`mtools` oracle suite. | Assumes contiguous cluster allocation after deletion; fails if clusters were reused. Linux `mkfs.fat` oracle skips on Windows; physical USB validation pending (`docs/HARDWARE_VALIDATION.md`). |
| **exFAT** | **Partial** | VBR & checksum, backup VBR (sectors 12–23), entry-set checksum, allocation bitmap, `NoFatChain` and FAT-chain recovery, orphaned entry-set scan fallback, and `mkfs.exfat` oracle suite. | Fragmented files without surviving FAT chains cannot be reconstructed; Linux loop-mount oracle requires root on CI. |
| **NTFS** | **Partial** | VBR & backup fallback, MFT USA fixup, resident + multi-run non-resident stream recovery, `LZNT1` compressed stream decompression (matched against Windows `RtlCompressBuffer`), `$FILE_NAME` paths, `$Bitmap` check, `$MFTMirr` fallback, `FILE` signature scan fallback, explicit EFS refusal, and `mkntfs` oracle suite. | Encrypted (EFS) streams are explicitly refused as `Unverified` / `Unrecoverable`; Linux `mkntfs` oracle skips on Windows. |
| **ext4** | **Partial** | Read-only primary (`+1024`) & backup superblock fallback, 32/64-byte group descriptors, block bitmap allocation checks, extent tree (`depth >= 0`) & legacy direct/indirect blocks, directory tree & unzeroed deleted slack entries. | Assumes surviving block pointers or directory entries; Linux `mkfs.ext4` oracle pending WSL/Linux CI. |
| **APFS / Btrfs** | **Not supported** | Not implemented for filesystem metadata recovery. | Raw signature carving can still scan sectors on unencrypted images. |
| **Encrypted Volumes (BitLocker)** | **Detection only** | Detects `-FVE-FS-` header at disk and partition boot sectors; blocks scanning with explicit explanation. | Decryption and key-based unlocking are not supported. |
| **E01 Forensic Images** | **Partial** | Read-only EWF v1 (`EVF`) single/multi-segment (`.E01`–`.E99`/`.EAA`+) container reader with zlib decompression, section Adler-32 checksum verification, `table`/`table2` lookup, and bounded LRU chunk cache. | Legacy EWF2 (`Ex01`), encrypted E01 containers, and real EnCase hardware sample suite pending. |

---

## 2. File Format Carving & Partitions

| Format | Status | Capabilities & Verified Scope | Honest Limitations |
|---|---|---|---|
| **Signature Carving (Core Verified)** | **Supported** | End-to-end carving & SHA-256 recovery verified against independent external encoders (`tests/integration/test_carving_independent_oracles.py`): Qt `QImage` (`JPG`, `PNG`, `BMP`, `WEBP`, `TIF`), Qt `QPdfWriter` (`PDF`), `libsqlite3` (`SQLite`), Python `zipfile` (`ZIP`), and `ffmpeg` (`MP4`, `MOV`, `AVI`, `WAV`, `GIF`, `MP3`). | Multi-gap (`>2` fragments) recovery is not supported; other sub-formats (`7z`, `HEIC/AVIF`, `CR2/NEF/ARW/DNG/CR3`, `OOXML/ODT`) await external encoders. |
| **Signature Carving** | **Partial** | 12 format validators (`7Z`, `BMP`, `GIF`, `JPEG`, `MP3` including raw headerless MPEG frames, `MP4/MOV/HEIC/AVIF/CR3`, `PDF`, `PNG`, `RAW/TIFF`, `SQLite`, `WAV/AVI/WEBP`, `ZIP/OOXML/ODT/ODS/ODP/EPUB`), parallel read-ahead, bi-fragment JPEG & MP4/MOV gap reassembly, `6/6` corpus structure match, `0/16` noise false positives, and mutation fuzzing. | Multi-gap (>2 fragments) recovery and encrypted container decryption are not supported; `7z`/`HEIC`/`Camera RAW`/`OOXML` verified on synthetic fixtures. |
| **Partitions & Lost Volumes** | **Partial** | MBR & EBR chain traversal (with cycle detection), primary + backup GPT CRC32 validation and recovery, `LostVolumeScanner` across FAT/exFAT/NTFS/ext4, `DeviceTriageService`, and opt-in capacity-wraparound probe. | Physical hardware verification against live damaged flash controllers pending (`docs/HARDWARE_VALIDATION.md`). |

---

## 3. Storage Safety, Imaging & Device Access

| Feature | Status | Capabilities & Verified Scope | Honest Limitations |
|---|---|---|---|
| **Read-Only Storage** | **Partial** | `ReadOnlyBlockDevice` interface (`DiskImageReader`, `MemoryBlockDevice`, `WindowsRawDeviceReader`), raw `.img`/`.dd`/`.raw`/`.bin`, fixed `.vhd` (`conectix` type 2), dynamic `.vhd` (`cxsparse` type 3 BAT), and read-only `.e01` (`EVF` v1 zlib). | Differencing `.vhd` chains and `Ex01` containers are refused cleanly; physical USB/SD hardware run pending (`docs/HARDWARE_VALIDATION.md`). |
| **Destination & Path Safety** | **Supported** | Same-volume and same-physical-disk refusal (`AmbiguousSeparationError` / `DestinationOnSourceError`), traversal/ADS/22 reserved Windows name sanitization, collision policies, `%LOCALAPPDATA%` default `work_directory`, free-space & FAT32 4 GiB pre-checks, atomic `.part` staging, `fsync`, and independent disk re-read SHA-256 verification. | Ambiguous/network paths are refused by design. |
| **Disk Imaging** | **Partial** | Both `DiskImagingPage` GUI and `recoverx image` CLI: ddrescue-style 3-pass copy/trim/scrape `DiskImagingService` with `RangeStatusMap`, `.map`/`.badsectors.json` exports, resume identity checks, and destination capacity/FAT32 guards. | Live physical disposable USB/SD hardware imaging validation pending (`docs/HARDWARE_VALIDATION.md`). |
| **Windows Raw Disk Access** | **Partial** | Runtime & AST-checked `WIN32_ALLOWLIST.md` guards, real `IOCTL_STORAGE_QUERY_PROPERTY` facts (`Unknown` fallback), active OS/boot/pagefile disk refusal, and explicit fixed-disk confirmation (`tools/spike_raw_read.py` ready). | **Physical USB/SD hardware validation not yet run** (`docs/WINDOWS_SPIKE_FINDINGS.md`, `docs/HARDWARE_VALIDATION.md`). |
| **Elevated Read Helper** | **Partial** | Binary `RXH2` IPC, `FILE_FLAG_FIRST_PIPE_INSTANCE`, `PIPE_REJECT_REMOTE_CLIENTS`, caller SID DACL + `GetNamedPipeClientProcessId` verification, HMAC `AUTH`, identity-matched `OPEN`, 1 MiB read cap, parent/idle watchdogs, non-blocking `CancelIoEx`, verified on real Windows named pipes. | Live UAC elevation click test against physical USB/SD hardware pending (`docs/HARDWARE_VALIDATION.md`). |

---

## 4. Application Services, Preview & Desktop UI

| Feature | Status | Capabilities & Verified Scope | Honest Limitations |
|---|---|---|---|
| **Session Persistence & Reports** | **Supported** | WAL SQLite `v5` schema (`v1`–`v4` migrations, including NTFS compression metadata), corruption backup/rebuild, normalized cross-platform `JobManager` locks, `ScanCoordinator` 10-step orchestration, JSON/HTML export with `Status` / `Method` / `AllocationState`. | Metadata only; no recovered file bytes stored in SQLite. |
| **Sandboxed File Preview** | **Supported** | Out-of-process worker with Win32 Job Objects (256 MiB RAM, `ActiveProcessLimit=1`, kill-on-close, `BasicUIRestrictions`) / POSIX `RLIMIT_AS`, stripped `TEMP`-isolated env, 10 MiB input cap, 8 MiB stdout cap, 5.0s timeout, pre-decode `QImageReader` bomb checks, and exclusive `Preview validated` gating. | Files > 10 MiB preview input cap show metadata/tail note safely. |
| **Desktop UI (PySide6)** | **Partial** | Offscreen-tested PySide6 desktop shell (`Dashboard`, `Devices`, `Disk Imaging`, `Scan Configuration`, `Scan Progress`, `Results`, `Reports`, `Settings`), light/dark themes, `QThread` workers, `Structure validated` + `AllocationState` views, fixed-disk confirmation, helper release state, and dynamic capabilities view. | Live physical hardware UI flow awaits attached disposable USB/SD media. |
