# RecoverX Test Strategy and Verification Guide

RecoverX employs a multi-tiered test harness designed to guarantee data recovery correctness, parser stability, memory safety, Win32 allowlist compliance, and read-only invariants.

---

## 1. Test Suite Architecture

```
tests/
|-- fixtures/               # Synthetic filesystem and media generators
|   |-- exfat_builder.py    # Synthetic exFAT disk image builder
|   |-- fat_builder.py      # Synthetic FAT12/16/32 image builder
|   |-- ntfs_builder.py     # Synthetic NTFS MFT/volume builder
|   +-- sample_files.py     # Valid & corrupted file payload generators
|-- fuzz/                   # Mutation fuzzing harnesses for carving & filesystem parsers
|-- integration/            # End-to-end workflows & Linux mkfs.* / mtools oracle tests
|   |-- test_end_to_end_session.py
|   |-- test_mkfs_exfat.py
|   |-- test_mkfs_fat.py
|   +-- test_mkfs_ntfs.py
|-- property/               # Property-based fuzzing tests (Hypothesis)
|   |-- test_exfat_hypothesis.py
|   |-- test_fat_hypothesis.py
|   |-- test_imaging_hypothesis.py
|   |-- test_ntfs_hypothesis.py
|   |-- test_partition_hypothesis.py
|   |-- test_storage_hypothesis.py
|   +-- test_validators_hypothesis.py
|-- safety/                 # Static & AST safety scanners (CLAUDE.md Rules 1, 7, 9)
|   |-- test_status_model_safety.py # Ensures only PreviewSandbox assigns PREVIEW_VALIDATED
|   |-- test_storage_safety.py      # Verifies ReadOnlyBlockDevice exposes zero write APIs
|   +-- test_win32_safety.py        # AST/regex scan against docs/WIN32_ALLOWLIST.md
+-- unit/                   # Isolated component, CLI, service, and UI tests
    |-- test_carving_*.py   # Carving scanner, parallel read-ahead, bi-fragment & 12 validators
    |-- test_destination_*.py # Path sanitization, separation guards, disk re-read SHA-256
    |-- test_ntfs_*.py      # NTFS MFT, fixup, data-runs, directory walk, EFS/compressed refusal
    |-- test_fat_*.py       # FAT BPB, LFN, cluster chains, orphaned dir-cluster scans
    |-- test_exfat_*.py     # exFAT VBR, allocation bitmap, stream sets, orphaned entry scans
    |-- test_gpt.py / test_mbr.py # Partition table parsers & backup GPT recovery
    |-- test_preview_sandbox.py # Sandboxed subprocess Job Object/RLIMIT caps & crashes
    |-- test_ui_*.py        # Headless PySide6 GUI tests (pytest-qt)
    +-- test_win32_*.py     # Win32 kernel32 allowlist and RXH2 named-pipe helper tests
```

---

## 2. Running the Test Suite

### Full Test Suite Execution
```powershell
# Activate your virtual environment
.venv\Scripts\activate

# Run full pytest suite headless (420+ collected tests)
$env:QT_QPA_PLATFORM = "offscreen"
pytest
```

### Running Specific Test Categories
```powershell
# Run safety AST & allowlist gates
pytest tests/safety

# Run property-based tests (Hypothesis)
pytest tests/property

# Run NTFS filesystem tests
pytest tests/unit/test_ntfs_* tests/property/test_ntfs_hypothesis.py

# Run UI tests offscreen
$env:QT_QPA_PLATFORM = "offscreen"
pytest tests/unit/test_ui_*
```

### Static & Type Checks
```powershell
ruff format --check .
ruff check .
mypy src tests tools
```

---

## 3. Property-Based & Mutation Testing

Binary parsers (MBR, GPT, FAT BPB, exFAT VBR, NTFS MFT records, and all 12 carving validators) are fuzz-tested against randomized, truncated, and adversarial byte sequences using Hypothesis (`tests/property/`) and mutation harnesses (`tests/fuzz/` and `.github/workflows/fuzz-nightly.yml`).

**Core Invariants Tested:**
1. **Crash Freedom:** Parsers must never raise unhandled exceptions or segfault on arbitrary input.
2. **Termination:** Parsers must never loop infinitely on cyclic directory chains or corrupt cluster runs, bounded by `AppConfig` ceilings.
3. **Bounds Preservation:** Parsers must never access memory beyond provided buffer boundaries or request out-of-range device offsets.

---

## 4. Synthetic Media Fixtures & Linux Oracles

To ensure deterministic, reproducible tests without requiring physical disks:
- **`SyntheticImageBuilder`:** Generates raw disk images with synthetic partition tables and injected file payloads.
- **`SyntheticFatBuilder` / `SyntheticExFatBuilder` / `SyntheticNtfsBuilder`:** Generate valid FAT12/16/32, exFAT, and NTFS test images with active/deleted entries and allocation bitmaps.
- **`FaultInjectionReader`:** Wraps a `ReadOnlyBlockDevice` to simulate bad sectors, device timeouts, disconnects, and short reads.
- **Linux Independent-Tool Oracle Suites (`tests/integration/test_mkfs_*.py`):** Validate recovery against real `mkfs.fat`+`mtools`, `mkfs.exfat`, and `mkntfs` images on Linux CI (`dosfstools`, `mtools`, `exfatprogs`, `ntfs-3g`); these skip cleanly on Windows hosts.

---

## 5. Hardware Testing Policy

> [!WARNING]
> Hardware tests (`tools/spike_raw_read.py`, `tools/hardware_validation.py`) communicate with physical storage devices (`\\.\PhysicalDriveX`).
> These tests are **strictly opt-in**, require explicit administrative privileges, and are **NEVER** run as part of automated CI.
> Use disposable, sacrificial USB flash drives or SD cards only. Never run hardware tests against disks containing valuable data. See [`docs/HARDWARE_VALIDATION.md`](docs/HARDWARE_VALIDATION.md).
