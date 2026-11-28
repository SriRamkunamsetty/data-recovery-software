# RecoverX v1.0.0 Release Notes

**Release Date:** November 28, 2026  
**Build Architecture:** Windows 10/11 x64 (AMD64)  
**Distribution Channel:** Build-from-source PyInstaller `onedir` bundle, Inno Setup installer, standalone setup wizard, portable `.zip`, and MSIX package (`packaging/`)  
**Target Environments:** Microsoft Windows 10 and Windows 11 (64-bit)

---

## 1. Executive Summary

RecoverX v1.0.0 is a local-first, forensic-grade data recovery application designed for removable block storage devices (USB flash drives, SD/microSD cards, external HDDs) and disk image files (`.raw`, `.img`, `.dd`, `.bin`, and fixed `.vhd`).

Engineered under strict read-only and destination-safety invariants, RecoverX guarantees that source media are never modified or written to, while enforcing physical disk separation for recovered files, disk images, and work directories. See [`docs/CAPABILITIES.md`](docs/CAPABILITIES.md) for the exact per-feature status ratings (`Supported`, `Partial`, `Not supported`).

---

## 2. Key Capabilities & Highlights

1. **Non-Destructive Read-Only Operation (`Partial` on physical hardware until USB run):**
   - Source block devices are opened exclusively in read-only mode (`GENERIC_READ`), enforced by runtime checks and static AST scanning (`tests/safety/test_win32_safety.py`).
   - Elevated physical device reads run via the isolated binary `RXH2` helper (`\\.\pipe\rxh2_<random>`) with caller SID DACL, `GetNamedPipeClientProcessId` verification, HMAC-SHA256 `AUTH`, OS/boot/pagefile disk refusal, and explicit fixed-disk confirmation.
2. **Filesystem Metadata Recovery (`Partial` — synthetic & Linux oracle suites; physical USB pending):**
   - **FAT12 / FAT16 / FAT32:** Recovers directory structures, LFN names, cluster chains, deleted entries (`0xE5`), and orphaned directory-cluster scan fallbacks.
   - **exFAT:** Parses VBR & backup VBR, entry-set checksums, Allocation Bitmap, `NoFatChain`/FAT-chain streams, and orphaned entry-set scan fallbacks.
   - **NTFS:** Parses primary and backup boot sectors, in-memory Update Sequence (Fixup) arrays, resident streams, multi-run non-resident data runs, `LZNT1` compressed streams, `$Bitmap`, `$MFTMirr`, and `FILE` signature scan fallbacks; explicitly refuses EFS-encrypted streams.
   - **ext4 (`Partial`):** Read-only primary (`+1024`) and backup superblock fallback, 32/64-byte group descriptors, block bitmap checks, extent trees and direct/indirect blocks, directory traversal, and unzeroed deleted slack entries.
3. **Raw File Carving (`Supported` for 14 Core Oracle Formats / `Partial` Overall Across 12 Validators):**
   - Verified end-to-end against external tools (`ffmpeg`, Qt `QImage`, Qt `QPdfWriter`, `libsqlite3`, `zipfile`) for `JPG`, `PNG`, `BMP`, `GIF`, `WEBP`, `TIF`, `PDF`, `MP4`, `MOV`, `AVI`, `WAV`, `MP3`, `ZIP`, and `SQLite`, with optional parallel read-ahead (`--workers`) and bi-fragment JPEG & MP4/MOV gap reassembly (`--fragment-reassembly`):
     - *Images:* JPEG (with EXIF thumbnail skip), PNG, GIF, BMP, HEIC/AVIF, TIFF/RAW (CR2, NEF, ARW, DNG) + Canon CR3, WEBP (RIFF).
     - *Documents & Archives:* PDF, ZIP / OOXML (DOCX, XLSX, PPTX, VSDX, XPS) / OpenDocument (ODT, ODS, ODP) / EPUB, 7-Zip (`7z`).
     - *Audio & Video:* MP4, MOV, M4A, RIFF (WAVE, AVI, WEBP), MP3 (ID3v2 + raw headerless MPEG frames).
     - *Databases:* SQLite 3.
4. **Out-of-Process Preview Sandbox (`Supported`):**
   - Untrusted candidate files are decoded inside an isolated subprocess (`PreviewSandbox`) with Win32 Job Object / POSIX `RLIMIT_AS` caps (`256 MiB` RAM, `ActiveProcessLimit=1`, `BasicUIRestrictions`, kill-on-close), stripped `TEMP`-isolated env, `10 MiB` input cap, `8 MiB` stdout cap, `4096px` downscale limit, pre-decode `QImageReader` bomb checks, and a `5.0s` timeout. Only successful sandbox decoding assigns `Preview validated`.
5. **Multi-Pass Disk Imaging (`Partial` — `DiskImagingPage` GUI & `recoverx image` CLI):**
   - 3-pass ddrescue-style acquisition (`copy`, `trim`, `scrape`) with `RangeStatusMap`, `.map`/`.badsectors.json` exports, resume identity checks, and destination capacity/FAT32 guards.
6. **Strict Destination Separation (`Supported`):**
   - Refuses recovery or imaging targeting any volume on the same physical disk as the source, sanitizes 22 Windows reserved filenames, stages atomically via `.recoverx_tmp_*.part`, and verifies SHA-256 via independent disk re-read prior to `os.replace`.
7. **Forensic Audit Reporting (`Supported`):**
   - Exports HTML and structured JSON reports with device serials, Sector 0 SHA-256 hashes, bad sector maps, `CandidateStatus` / `AllocationState`, and per-file SHA-256 digests.

---

## 3. System Requirements

- **Operating System:** Windows 10 (version 1809 or higher) or Windows 11 (64-bit).
- **Processor:** x86-64 / AMD64 architecture.
- **Memory:** Minimum 4 GB RAM (8 GB recommended for large carving operations).
- **Storage:** Dedicated secondary drive or external storage with free space exceeding recovered/imaged output.
- **Privileges:** Standard user (`asInvoker`) for disk images and GUI launch; Administrator elevation (prompted on-demand via UAC for the `RXH2` helper) when opening raw physical block devices (`\\.\PhysicalDriveX`).

---

## 4. Packaging & Integrity Verification

Build release artifacts locally from source (see [`BUILDING.md`](BUILDING.md)):
- **Standalone `onedir` App:** `dist\recoverx\recoverx.exe` (`python packaging\build_exe.py` or `pyinstaller --noconfirm packaging\recoverx.spec`)
- **Inno Setup 6 Installer:** `dist\installer\recoverx-setup-1.0.0-windows-x64.exe` (`iscc.exe packaging\installer.iss`)
- **Portable ZIP & Wizard:** `dist\RecoverX-v1.0.0-Windows-x64.zip` and `dist\RecoverX-Setup-v1.0.0.exe` (`python packaging\build_installer.py`)
- **Microsoft Store MSIX:** `dist\RecoverX-v1.0.0-Store.msix` (`python packaging\build_msix.py`)

Generate and verify SHA-256 checksums for built artifacts using `packaging/generate_checksums.py` and PowerShell:

```powershell
python packaging\generate_checksums.py dist
Get-FileHash -Algorithm SHA256 dist\RecoverX-v1.0.0-Windows-x64.zip
```

---

## 5. Known Limitations & Pending Owner Actions

1. **Physical Hardware Validation Pending (`docs/HARDWARE_VALIDATION.md`):** Automated tests and offscreen smoke checks pass on synthetic media and Windows named pipes; live physical disposable USB/SD hardware validation (`tools/spike_raw_read.py`, `tools/hardware_validation.py`) has not yet been run on attached physical media.
2. **Linux Oracle Tests:** Independent `mkfs.fat`/`mtools`, `mkfs.exfat`, and `mkntfs` integration suites skip on Windows hosts and run on the Ubuntu Linux CI job.
3. **Physical Hardware Failures & TRIM:** Software cannot repair mechanical/controller failures or recover blocks already zeroed by SSD/flash TRIM commands.
4. **BitLocker, Differencing VHDs & EWF2:** BitLocker-encrypted volumes (`-FVE-FS-`), differencing `.vhd` parent chains (`DiskType=4`), EFS encryption, APFS/Btrfs metadata, and EWF2 (`Ex01`) containers are not supported (read-only Dynamic `.vhd` `DiskType=3` and EWF v1 `.e01` are supported).
5. **License & Authenticode Certificate (Owner Actions):** Root `LICENSE` and `pyproject.toml` remain marked `"Owner to decide"` (ADR 019 & ADR 025); production binaries require an owner-supplied OV/EV Authenticode certificate (`packaging/SIGNING.md`) prior to public distribution.
