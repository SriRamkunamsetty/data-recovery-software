<p align="center">
  <img src="website/assets/logo.svg" width="130" height="130" alt="RecoverX Forensic Suite Logo">
</p>

<h1 align="center">RecoverX • Forensic Data Recovery Suite</h1>

<p align="center">
  <b>Local-first, non-destructive data recovery suite for Windows 10/11 x64</b><br>
  Strict Read-Only Direct I/O • Multi-Filesystem Metadata Reconstruction (FAT12/16/32, exFAT, NTFS) • 12 Format Carving Validators • Cryptographic SHA-256 Auditing
</p>

<p align="center">
  <a href="https://www.microsoft.com/windows"><img src="https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011%20x64-blue.svg" alt="Platform: Windows 10/11 x64"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.12-blue.svg" alt="Python: 3.12"></a>
  <a href="https://www.qt.io/"><img src="https://img.shields.io/badge/GUI-PySide6%20(Qt%206.12)-green.svg" alt="GUI: PySide6 6.12"></a>
  <a href="SECURITY.md"><img src="https://img.shields.io/badge/Safety-100%25%20Offline%20%26%20Read--Only-brightgreen.svg" alt="Safety: 100% Offline & Read-Only"></a>
  <a href="#building-and-packaging"><img src="https://img.shields.io/badge/Version-v1.0.0%20(Pre--Hardware%20Validation)-orange.svg" alt="Version: v1.0.0"></a>
</p>

---

## Overview

**RecoverX** is a local-first, forensic-grade Windows 10/11 x64 desktop data recovery application engineered specifically for removable block storage media (USB flash drives, SD/microSD cards, CF cards, external HDDs) and disk image files (`.raw`, `.img`, `.dd`, `.bin`, and fixed `.vhd`).

Built strictly under non-destructive invariants, RecoverX guarantees that source media are never modified or written to, while enforcing physical disk separation to prevent accidental overwrites of existing data. Capability ratings are tracked honestly in [docs/CAPABILITIES.md](docs/CAPABILITIES.md) (see [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md) for pending physical USB/SD hardware validation).

---

## Application Screenshots & Visual Tour

### 1. Dashboard & Media Triage
Primary overview featuring quick-action recovery cards, detected block devices, and recent session history.

![RecoverX Dashboard](website/assets/01_dashboard.png)

---

### 2. Device Selection & Storage Triage
Non-destructive physical disk inspection and disk image loader (`.raw`, `.dd`, `.img`, `.bin`, fixed `.vhd`). Automatically inspects sector size, partition table scheme (MBR / GPT), filesystem geometry, and read-barrier health via **Check device**.

![Device Selection & Media Triage](website/assets/02_device_selection.png)

---

### 3. Scan Mode & Advanced Carving Options
Choose between **Quick scan** (filesystem metadata tables and allocation maps + lost partitions) and **Deep scan** (adds raw sector-by-sector signature carving), plus UI controls for parallel read-ahead workers (`workers`) and experimental bi-fragment gap reassembly (`enable_fragment_reassembly`) across **12 format validators**.

![Scan Mode & Signature Scope](website/assets/03_scan_configuration.png)

---

### 4. Real-Time Telemetry & Multi-Pass Disk Imaging
Live radial progress gauge tracking sector sweep progress, real sector LBA offsets, streaming read throughput (MB/s), unreadable sector indicators on `DiskMap`, and live activity logs — plus the **Disk Imaging** page (`DiskImagingPage`) for 3-pass copy/trim/scrape `.img` + `.map` acquisition before scanning damaged drives.

![Real-Time Scan Progress](website/assets/04_scan_progress.png)

---

### 5. Recovery Results & Reconstructed Paths
Explore recovered files organized by category or original relative path. Every candidate displays file size, detection method (*Metadata* vs *Carving* / *Both* / *Reassembled*), allocation state (`AllocationState`), and factual status (`CandidateStatus`). Includes search, filter, sandboxed preview, and multi-file extraction.

![Recovery Results & Reconstructed Tree](website/assets/05_recovery_results.png)

---

### 6. Cryptographic Audit & Forensic Report
Session audit report detailing device serial numbers, pre-scan and post-scan Sector 0 SHA-256 integrity hashes, unreadable sector counts, per-file recovery outcomes, and file type breakdown. One-click export to HTML and structured JSON.

![Forensic Audit Report](website/assets/06_forensic_report.png)

---

### 7. Application Settings & Honest Engine Capabilities
Toggle system appearance (**Dark Mode** / **Light Mode**), activate **Demo Mode** (synthetic in-memory FAT16 image for testing without physical drives), and inspect live engine capabilities loaded directly from [docs/CAPABILITIES.md](docs/CAPABILITIES.md).

![Application Settings & Engine Capabilities](website/assets/07_application_settings.png)

---

## Key Features

- **Strictly Read-Only Operation:** Source devices are opened exclusively in read-only mode (`GENERIC_READ`). Hardware write, format, and partition-modify commands are structurally prohibited and checked statically (`tests/safety/test_win32_safety.py`).
- **Filesystem Metadata Recovery (`Partial` — pending Linux CI oracle & physical USB runs):**
  - **FAT12 / FAT16 / FAT32:** Recovers directory structures, cluster chains, deleted directory entries (`0xE5`), LFN names, and orphaned directory-cluster scan fallbacks.
  - **exFAT:** Reconstructs full Unicode filenames up to 255 characters, entry-set checksums, allocation bitmaps, `NoFatChain`/FAT-chain recovery, and orphaned entry-set scans.
  - **NTFS:** Parses primary and backup boot sectors, Update Sequence (Fixup) arrays, resident streams, non-resident data runs, `LZNT1` compressed streams, `$Bitmap`, `$MFTMirr`, and `FILE` signature scan fallbacks; explicitly refuses encrypted (EFS) streams.
  - **ext4 (`Partial`):** Read-only primary (`+1024`) and backup superblock fallback, 32/64-byte group descriptors, block bitmap checks, extent trees and direct/indirect blocks, directory traversal, and unzeroed deleted slack entry recovery.
- **File Carving (`Core Verified` `Supported` / 12 Validators Overall `Partial`):** Sliding-window carver with optional parallel read-ahead (`workers` + `readahead_chunks`), bi-fragment JPEG and MP4/MOV gap reassembly (`BiFragmentReassembler`), independent external-tool oracle verification for 14 core formats (`JPG`, `PNG`, `BMP`, `GIF`, `WEBP`, `TIF`, `PDF`, `MP4`, `MOV`, `AVI`, `WAV`, `MP3`, `ZIP`, `SQLite`), and structural validators for:
  - *Images:* JPEG (with EXIF thumbnail skip), PNG, GIF, BMP, HEIC/AVIF, TIFF-based RAW (CR2, NEF, ARW, DNG) + Canon CR3, WEBP (via RIFF).
  - *Documents & Archives:* PDF, ZIP / OOXML (DOCX, XLSX, PPTX, VSDX, XPS) / OpenDocument (ODT, ODS, ODP) / EPUB, 7-Zip (`7z`).
  - *Audio & Video:* MP4, MOV, M4A, RIFF (WAVE, AVI, WEBP), MP3 (ID3v2 + raw headerless MPEG frames).
  - *Databases:* SQLite 3.
- **Out-of-Process Preview Sandbox (`Supported`):** Decodes untrusted candidate files inside an isolated, killable subprocess with Win32 Job Object / POSIX `RLIMIT_AS` caps (`256 MiB` memory, `ActiveProcessLimit=1`, `10 MiB` input cap, `8 MiB` stdout cap, `4096px` downscale limit, pre-decode `QImageReader` bomb checks, and a `5.0s` timeout).
- **Multi-Pass Disk Imaging (`Partial` — GUI `DiskImagingPage` & CLI `recoverx image`):** 3-pass ddrescue-style acquisition engine (`copy`, `trim`, `scrape`) with `RangeStatusMap`, `.map`/`.badsectors.json` exports, and resume identity verification.
- **Strict Destination Separation (`Supported`):** Queries Windows IOCTLs to refuse recovery targeting the source volume or physical disk, sanitizes 22 reserved Windows filenames, stages atomically via `.part` files, and verifies post-write disk re-read SHA-256.
- **Forensic Audit Reporting (`Supported`):** Exports HTML and structured JSON reports containing device serial numbers, bad sector maps, `CandidateStatus` / `AllocationState`, and SHA-256 hashes.

---

## Core Safety Rules (Never Relaxed)

1. **Read-Only Invariant:** Hardware readers never issue write commands or modifying IOCTLs.
2. **Physical Disk Separation:** Nothing RecoverX creates (recovered files, images, session databases, logs, temp files) goes on the source device or on any volume of the same physical disk.
3. **Factual Statuses Only:** No speculative percentage "recovery chances". Statuses are reported factually (`Metadata recovered`, `Signature matched`, `Structure validated`, `Preview validated`, `Partially readable`, `Truncated`, `Unverified`, `Recovery failed`) alongside a separate `AllocationState`.
4. **100% Offline & Private:** Zero network communication. No telemetry, analytics, or phone-home calls.

---

## Building and Packaging

Release artifacts are built locally from source using the scripts in [`packaging/`](packaging/) (pre-built downloadable binaries are not committed to the repository; Authenticode signing and final `LICENSE` selection remain owner actions):

| Target | Command / Spec | Output |
| :--- | :--- | :--- |
| **Standalone `onedir` App** | `python packaging/build_exe.py` (or `pyinstaller --noconfirm packaging/recoverx.spec`) | `dist/recoverx/recoverx.exe` |
| **Inno Setup 6 Installer** | `iscc.exe packaging\installer.iss` | `dist/installer/recoverx-setup-1.0.0-windows-x64.exe` |
| **Standalone Wizard & ZIP** | `python packaging/build_installer.py` | `dist/RecoverX-v1.0.0-Windows-x64.zip` & `dist/RecoverX-Setup-v1.0.0.exe` |
| **Microsoft Store MSIX** | `python packaging/build_msix.py` | `dist/RecoverX-v1.0.0-Store.msix` |

See [BUILDING.md](BUILDING.md) and [packaging/SIGNING.md](packaging/SIGNING.md) for full instructions.

---

## Quick Start

### Running the Desktop GUI
```bash
recoverx gui
```

### Command-Line Interface (CLI)
```bash
# Scan a raw disk image or fixed .vhd for recoverable files
recoverx scan C:\forensics\usb_dump.raw

# Scan with parallel read-ahead workers and bi-fragment reassembly, output JSON
recoverx scan C:\forensics\usb_dump.raw --workers 4 --fragment-reassembly --json

# Recover files to a safe separate destination
recoverx recover C:\forensics\usb_dump.raw D:\recovered_files --collision-policy rename

# Analyze partition tables (MBR/GPT) and lost volumes
recoverx partitions C:\forensics\usb_dump.raw

# Acquire a 3-pass forensic disk image (copy, trim, scrape)
recoverx image \\.\PhysicalDrive1 D:\images\drive1_backup.raw
```

---

## Repository & Module Map

```text
src/recoverx/
  domain/          Immutable models (StorageDevice, RecoveryCandidate, CandidateStatus, AllocationState)
  infrastructure/  ReadOnlyBlockDevice, DiskImageReader (raw + fixed VHD), Win32 kernel32/RXH2 IPC, SQLite v4
  partitions/      MBR/EBR, GPT primary+backup CRC32, LostVolumeScanner
  filesystems/     FAT12/16/32, exFAT, NTFS ($MFT, $ATTRIBUTE_LIST, $Bitmap, orphan scans)
  carving/         CarvingScanner (parallel read-ahead), BiFragmentReassembler, 12 FormatValidators
  services/        DeviceTriageService, ScanCoordinator, DiskImagingService, RecoveryService, ReportService
  presentation/    8-page PySide6 UI (incl. DiskImagingPage), QThread workers, Job-Object PreviewSandbox
tools/             Carving/corpus benchmarks & opt-in read-only hardware validation scripts
packaging/         PyInstaller spec, Inno Setup (installer.iss), standalone wizard, MSIX & checksums
scripts/           Clean-machine smoke suite & UI screenshot generator
tests/             Unit, safety (Win32 AST & status), Hypothesis property, mutation fuzz & Linux mkfs* oracles
```

---

## Documentation Roadmap

| Document | Description |
| :--- | :--- |
| **[docs/CAPABILITIES.md](docs/CAPABILITIES.md)** | Single source of truth for factual tri-state capability ratings (`Supported` / `Partial` / `Not supported`). |
| **[USER_GUIDE.md](USER_GUIDE.md)** | Step-by-step user manual with workflows, CLI flags, and troubleshooting FAQ. |
| **[ARCHITECTURE.md](ARCHITECTURE.md)** | Layer breakdown (Presentation -> Services -> Domain -> Infrastructure), threading model, and `RXH2` IPC helper architecture. |
| **[RECOVERY_LIMITATIONS.md](RECOVERY_LIMITATIONS.md)** | Logical deletion vs overwrite, SSD TRIM mechanics, encryption, and the 5-step safety checklist. |
| **[SECURITY.md](SECURITY.md)** | Security threat model, sandboxed preview decoding, `RXH2` named-pipe protocol, and vulnerability reporting. |
| **[BUILDING.md](BUILDING.md)** | Building from source, PyInstaller `onedir`, Inno Setup (`packaging/installer.iss`), and `signtool.exe` signing. |
| **[TESTING.md](TESTING.md)** | Test strategy, unit/property/safety/oracle suites, synthetic fixtures, and offscreen Qt testing. |
| **[docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md)** | Disposable USB/SD hardware validation checklist and runbook. |
| **[docs/MICROSOFT_STORE_DEPLOYMENT_GUIDE.md](docs/MICROSOFT_STORE_DEPLOYMENT_GUIDE.md)** | Packaging and publishing the MSIX bundle to the Microsoft Store. |
| **[docs/LICENSES.md](docs/LICENSES.md)** | Third-party dependency inventory and LGPLv3 dynamic linking compliance terms. |
| **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)** | Full legal notices and license texts for Qt, PySide6, Python, Hypothesis, and other libraries. |
| **[CHANGELOG.md](CHANGELOG.md)** | Chronological history of deliverables (`M1`–`M29` / `v1.0.0`). |
| **[RELEASE_NOTES.md](RELEASE_NOTES.md)** | Release notes for RecoverX `v1.0.0`. |

---

## Development Setup

```powershell
# Create Python 3.12 virtual environment
uv venv --python 3.12
.venv\Scripts\activate

# Install in editable mode with development tools
uv pip install -e ".[dev]"
uv pip install pyinstaller==6.13.0

# Run verification checks
ruff format --check .
ruff check .
mypy src tests tools
pytest
```

---

## License

The RecoverX root repository is currently marked **"Owner to decide"** (see [LICENSE](LICENSE) and [docs/DECISIONS.md](docs/DECISIONS.md) ADR 019 & ADR 025). All third-party libraries retain their original open-source licenses.
