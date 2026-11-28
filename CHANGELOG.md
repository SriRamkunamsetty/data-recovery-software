# Changelog

All notable changes to RecoverX are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.0.0] - 2026-11-28

### Added
- **Wave 1 & Wave 2 (M14–M29 + Packaging & Safety Unification):**
  - **12 Format Validators & Enhanced Carving:** Added `SevenZipValidator` (`.7z`), `AVIF` and Canon `CR3` (`IsoBmffValidator`), OpenDocument `ODT`/`ODS`/`ODP` & `EPUB` (`ZipValidator`), raw headerless MPEG frame sync (`Mp3Validator`), and `WEBP` (`RiffValidator`); added parallel read-ahead (`workers`, `readahead_chunks`) and `BiFragmentReassembler` (`SegmentedBlockDevice`) for single-gap JPEG and MP4/MOV recovery.
  - **Read-Only Container Support (`Fixed & Dynamic VHD`, `E01`):** Extended `DiskImageReader` to parse fixed `.vhd` (`conectix` type 2), dynamic `.vhd` (`cxsparse` type 3 BAT + sector bitmap), and read-only multi-segment `.e01` (`EVF` v1 zlib chunks with Adler-32 checks and LRU chunk cache), while cleanly refusing differencing VHD chains and unsupported `Ex01` containers.
  - **Desktop GUI & Disk Imaging:** Redesigned PySide6 high-DPI shell with light/dark themes, dynamic capability rows backed by `docs/CAPABILITIES.md` (with frozen `_MEIPASS` resolution), `.e01` image file-dialog filters, `DiskImagingPage` GUI alongside `recoverx image` CLI, explicit `"Check device"` hardware triage, fixed-disk confirmation, and `Structure validated` / `AllocationState` display.
  - **Hardened `RXH2` Elevated Read Helper:** Pure binary length-prefixed framing (`\\.\pipe\rxh2_<random>`), `FILE_FLAG_FIRST_PIPE_INSTANCE`, `PIPE_REJECT_REMOTE_CLIENTS`, caller SID DACL + `GetNamedPipeClientProcessId` verification, HMAC-SHA256 `AUTH`, identity-re-enumerated `OPEN`, parent/idle watchdogs, non-blocking `CancelIoEx`, and 1 MiB server read caps.
  - **Sandboxed File Preview (`PreviewSandbox`):** Win32 Job Object (`256 MiB` RAM, `ActiveProcessLimit=1`, kill-on-close, `BasicUIRestrictions`) / POSIX `RLIMIT_AS`, stripped `TEMP`-isolated env, `10 MiB` input cap, `8 MiB` stdout cap, `5.0s` timeout, pre-decode `QImageReader` bomb checks, and exclusive `Preview validated` gating verified by AST scanner `tests/safety/test_status_model_safety.py`.
  - **Filesystem Coverage, Resilience & SQLite `v5`:** Added read-only `ext4` metadata recovery (`src/recoverx/filesystems/ext4/` — primary/backup superblocks, 32/64-byte GDT, block bitmap checks, extent tree + legacy direct/indirect blocks, directory slack entries) and pure-Python NTFS `LZNT1` compressed stream decompression (matched against Windows `RtlCompressBuffer`, while strictly refusing EFS streams); added orphaned FAT/exFAT/NTFS fallbacks, `AppConfig` bounds ceilings, SQLite `v5` migrations, and independent disk re-read SHA-256 verification.
  - **Independent Carving Oracles:** Added `tests/integration/test_carving_independent_oracles.py` verifying end-to-end carving and SHA-256 recovery against `ffmpeg`, Qt `QImage`, Qt `QPdfWriter`, `libsqlite3`, and Python `zipfile` across 14 core formats (`JPG`, `PNG`, `BMP`, `GIF`, `WEBP`, `TIF`, `PDF`, `MP4`, `MOV`, `AVI`, `WAV`, `MP3`, `ZIP`, `SQLite`).
  - **Supply Chain, Safety & Packaging Unification:** Unified `1.0.0` versioning across `_version.py`, `pyproject.toml`, `settings_page.py`, `AppxManifest.xml`, `build_installer.py`, `build_msix.py`, `installer_wizard.py` (with `winreg` + env-var PowerShell safety), and canonical `packaging/installer.iss`; updated `.github/workflows/ci.yml` to build `packaging/recoverx.spec` and run `scripts/smoke_test_clean_machine.py --exe`; added `requirements-lock.txt`, `pip-audit`, nightly mutation fuzzing, and Linux `mkfs.*` oracle suites.
  - **Documentation & Architecture Records:** Added ADR 026 and ADR 027 in `docs/DECISIONS.md` and synchronized all capability ratings across `docs/CAPABILITIES.md`, `RECOVERY_LIMITATIONS.md`, and `src/recoverx/presentation/capabilities.py`.

- **M13: Packaging, Documentation and Release System:**
  - Standalone PyInstaller `onedir` distribution maintaining dynamically linked Qt libraries to comply with LGPLv3 (ADR 018).
  - Multi-resolution Windows application icon (`assets/icon.ico`) with 256, 128, 64, 48, 32, 16 pixel frames.
  - Windows PE version resource (`packaging/version_info.txt`) and manifest (`packaging/recoverx.manifest`) declaring PerMonitorV2 high-DPI awareness and least-privilege `asInvoker` security.
  - Inno Setup 6 installer script (`packaging/installer.iss`) with 64-bit architecture enforcement, clean uninstaller, and Start Menu / Desktop shortcuts.
  - Machine-readable SPDX 2.3 Software Bill of Materials (`docs/SBOM.json`) and third-party license inventory (`docs/LICENSES.md`, `THIRD_PARTY_NOTICES.md`).
  - Release checksum generator (`packaging/generate_checksums.py`) and Windows Authenticode signing guide (`packaging/SIGNING.md`).
  - Automated clean-machine smoke test scripts (`scripts/smoke_test_clean_machine.py`, `scripts/smoke_test_clean_machine.ps1`).
  - ADR 018 through ADR 026 in `docs/DECISIONS.md`.

- **M1–M12: Core Recovery Engine, Filesystems, Imaging & Desktop UI:**
  - Read-only `ReadOnlyBlockDevice` abstraction (`DiskImageReader`, `FaultInjectionReader`, `MemoryBlockDevice`).
  - MBR/EBR and GPT (with backup CRC32 fallback) partition analysis and `LostVolumeScanner`.
  - FAT12/16/32, exFAT, and NTFS metadata parsers with allocation bitmap verification.
  - 3-pass ddrescue-style `DiskImagingService` (`copy`, `trim`, `scrape`) with `RangeStatusMap` and `.map`/`.badsectors.json` exports.
  - Destination volume/physical disk separation (`WindowsVolumeIdentityResolver`), 22 reserved-name sanitization, atomic `.part` staging, and HTML/JSON audit reports.
