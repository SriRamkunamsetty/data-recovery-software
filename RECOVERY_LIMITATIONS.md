# RecoverX Recovery Capabilities and Technical Limitations

This document provides a factual, forensic-grade explanation of RecoverX capabilities, boundary conditions, data loss mechanics, and critical user safety procedures. Capability ratings strictly mirror [`docs/CAPABILITIES.md`](docs/CAPABILITIES.md) (`CLAUDE.md` Rule 10).

---

## 1. Supported Capabilities Matrix

RecoverX adheres strictly to factual reporting. Statuses are never probabilistic percentages.

### A. Filesystem Metadata Recovery
| Filesystem | Status | What Can Be Recovered | Technical Limitations |
| :--- | :--- | :--- | :--- |
| **FAT12 / FAT16 / FAT32** | **Partial** | Original filenames, LFN names, directory paths, file sizes, timestamps, deleted directory entries (`0xE5`), orphaned directory-cluster scan fallback, contiguous unallocated streams, `mkfs.fat`+`mtools` oracle suite. | Fragmented deleted files with zeroed FAT clusters cannot be reconstructed beyond contiguous clusters; Linux oracle skips on Windows, physical hardware run pending (`docs/HARDWARE_VALIDATION.md`). |
| **exFAT** | **Partial** | Full Unicode filenames up to 255 UTF-16 characters, folder hierarchies, entry-set checksums, allocation bitmap, `NoFatChain` and FAT-chain streams, orphaned entry-set scan fallback, `mkfs.exfat` oracle suite. | Deleted files whose clusters are overwritten in the Allocation Bitmap cannot be recovered safely; Linux loop-mount oracle requires root. |
| **NTFS** | **Partial** | Standard Information & File Name attributes (Win32 & DOS namespaces), hierarchical paths, deleted MFT records, `$MFTMirr` + `FILE` signature scan fallback, resident & multi-run non-resident data runs, `LZNT1` compressed stream decompression (`RtlCompressBuffer`-verified), `$Bitmap` checks, `mkntfs` oracle suite. | EFS-encrypted (`$LOGGED_UTILITY_STREAM` / `FILE_ATTRIBUTE_ENCRYPTED`) files are explicitly refused as `Unverified` / `Unrecoverable`; decryption is not supported; Linux `mkntfs` oracle skips on Windows. |
| **ext4** | **Partial** | Primary (`+1024`) & backup superblock fallback, 32/64-byte group descriptors, block bitmap allocation checks, extent tree (`depth >= 0`) & legacy direct/indirect blocks, directory tree & unzeroed deleted slack entries. | Assumes surviving block pointers or unzeroed directory entries; Linux `mkfs.ext4` oracle pending WSL/Linux CI. |
| **APFS / Btrfs** | **Not supported** | N/A | macOS and Btrfs native filesystems are not parsed for metadata. Raw carving still functions over the block device. |

### B. Raw File Carving Formats (12 Validators — 14 Core Formats `Supported`, Remaining Variants `Partial`)
| Format Group | Extensions | Status | Carving & Validation Mechanism |
| :--- | :--- | :--- | :--- |
| **Images & Photos** | JPEG / JPG | **Supported** | SOI (`FF D8`), SOF segment geometry, SOS scanning, APP1 EXIF thumbnail skip, unexpected-marker `Truncated` stop, bi-fragment gap reassembly (`BiFragmentReassembler`), EOI (`FF D9`) verification. Verified against Qt `QImage` oracle. |
| | PNG | **Supported** | 8-byte signature, chunk walker (`IHDR`, `IDAT`, `PLTE`), CRC32 verification, `IEND` delimiter. Verified against Qt `QImage` oracle. |
| | GIF | **Supported** | Header (`GIF87a`/`GIF89a`), screen descriptor, sub-block walker, trailer (`0x3B`). Verified against `ffmpeg` oracle. |
| | BMP | **Supported** | `BM` magic, DIB header (12, 40, 52, 56, 108, 124 bytes), row padding calculation. Verified against Qt `QImage` oracle. |
| | WEBP (RIFF) | **Supported** | RIFF container walker (`WEBP` FourCC, `VP8 ` / `VP8L` / `VP8X` chunk lengths and 2-byte word alignment). Verified against Qt `QImage` oracle. |
| | TIFF | **Supported** | TIFF IFD directory walker (`StripOffsets`/`TileOffsets` bounds checks). Verified against Qt `QImage` oracle. |
| | HEIC / AVIF | **Partial** | ISO base media `ftyp` box with `heic`/`mif1`/`msf1`/`avif`/`avis` brand parsing and `meta` box bounds (synthetic fixture tested). |
| | Camera RAW (CR2/NEF/ARW/DNG/CR3) | **Partial** | TIFF IFD directory walker (`CR2`/`NEF`/`ARW`/`DNG`) and ISOBMFF `ftyp` (`crx `) box walker (`CR3`) tested on synthetic fixtures. |
| **Documents & Archives** | PDF | **Supported** | `%PDF-` header version check, xref / trailer resolution, `%%EOF` verification. Verified against Qt `QPdfWriter` oracle. |
| | ZIP | **Supported** | Local file header (`PK\x03\x04`), Central Directory (`PK\x01\x02`), EOCD (`PK\x05\x06`), `AppConfig.max_zip_entries` ceiling. Verified against Python `zipfile` oracle. |
| | OOXML / ODF / EPUB | **Partial** | ZIP container inspection classifying `DOCX/XLSX/PPTX/VSDX/XPS`, OpenDocument `ODT/ODS/ODP`, and `EPUB` (synthetic fixture tested). |
| | 7-Zip (`7z`) | **Partial** | 32-byte signature header (`7z\xbc\xaf'\x1c`), `StartHeaderCRC`, `NextHeaderOffset`/`Size` bounds, and `NextHeaderCRC` verification (synthetic fixture tested). |
| **Audio & Video** | MP4 / MOV / M4A | **Supported** | Atom hierarchy walker (`ftyp`, `moov`, `mdat`), 64-bit atom sizes, bi-fragment gap reassembly. Verified against `ffmpeg` oracle (`MP4`, `MOV`). |
| | WAV / AVI (RIFF) | **Supported** | RIFF chunk container walker (`WAVE`, `AVI `), 2-byte alignment padding. Verified against `ffmpeg` oracle (`WAV`, `AVI`). |
| | MP3 | **Supported** | ID3v2 syncsafe header decoder and raw headerless MPEG Layer III frame sync (`0xFFFB`, `0xFFF3`, `0xFFF2`) chain validation. Verified against `ffmpeg` oracle. |
| **Databases** | SQLite 3 | **Supported** | 100-byte header, page size power-of-two check, B-tree page 1 verification. Verified against `libsqlite3` oracle. |

### C. Disk Imaging & Container Formats
| Feature / Format | Status | Capabilities & Scope | Technical Limitations |
| :--- | :--- | :--- | :--- |
| **Disk Imaging (`DiskImagingPage` GUI & `recoverx image` CLI)** | **Partial** | 3-pass ddrescue-style acquisition (`copy`, `trim`, `scrape`) with `RangeStatusMap`, `.map`/`.badsectors.json` exports, resume identity checks, and destination capacity/FAT32 guards. | Live physical disposable USB/SD hardware validation pending (`docs/HARDWARE_VALIDATION.md`). |
| **Raw, VHD & E01 Images** | **Partial** | Read-only `DiskImageReader` for `.raw`/`.img`/`.dd`/`.bin`, fixed `.vhd` (`conectix` type 2), dynamic `.vhd` (`cxsparse` type 3 BAT), and E01 (`EVF` v1 zlib multi-segment with Adler-32 verification). | Differencing `.vhd` (type 4) chains and EWF2 (`Ex01`) containers are unsupported and refused cleanly; real EnCase hardware sample suite pending. |

---

## 2. Fundamental Data Recovery Mechanics

Understanding why files can or cannot be recovered requires understanding the physical and logical layers of digital storage:

```
+-----------------------------------------------------------------------+
| 1. LOGICAL DELETION (High Recovery Likelihood)                        |
|    - Filesystem marks directory entry deleted (e.g. 0xE5 or MFT flag) |
|    - Allocation bitmap clears cluster bits                            |
|    - Actual file content remains untouched on disk sectors            |
+-----------------------------------------------------------------------+
                                  |
                                  v
+-----------------------------------------------------------------------+
| 2. DATA OVERWRITE (Zero Recovery Likelihood)                          |
|    - New files written to unallocated clusters                        |
|    - TRIM command issued on SSD / flash drives                        |
|    - Overwritten magnetic or NAND cells cannot be reconstructed       |
+-----------------------------------------------------------------------+
```

### A. Logical Deletion vs. Data Overwrite
- **Logical Deletion:** When a file is deleted in Windows, the operating system typically does not erase the actual file bytes. Instead, it marks the directory entry or MFT record as inactive and marks the clusters as available in the allocation bitmap. **As long as no new data is written to those clusters, the file is recoverable.**
- **Overwritten Data:** Once a cluster has been reallocated and written over with new data, the previous data is permanently lost. Modern magnetic hard drives and flash memory drives cannot reconstruct previously overwritten data through software.

### B. Solid-State Drives (SSDs) and TRIM / Wear-Leveling
- On modern SSDs, USB flash drives with active controllers, and SD cards supporting TRIM/Deallocate:
- When a file is deleted, the operating system issues a `TRIM` command. The flash memory controller immediately wipes the logical block address or returns all zeroes upon read, even if the background garbage collection has not yet physically recycled the block.
- For SSDs with TRIM enabled, deleted file recovery via software carvers is often impossible unless the drive was disconnected immediately before TRIM commands were dispatched.

### C. File Fragmentation
- File carvers identify files by scanning for contiguous byte signatures.
- If a file was fragmented across non-contiguous clusters (common on heavily used FAT32 drives), contiguous carving recovers the first contiguous segment up to the next fragment. Optional `--fragment-reassembly` (`BiFragmentReassembler`) can bridge single intervening gaps for JPEG and MP4/MOV streams; >2-fragment carving is not supported.
- Filesystem metadata recovery (FAT, exFAT, NTFS) can recover fragmented files only if the cluster runlists or FAT chains survived deletion.

### D. Encryption and BitLocker
- Volumes encrypted with BitLocker, VeraCrypt, or hardware full-disk encryption present random-looking high-entropy bytes.
- RecoverX cannot bypass encryption. To recover data from an encrypted volume, the volume must be unlocked in Windows with the legitimate recovery key/password so the decrypted virtual volume is presented.

### E. Physical Hardware Failure
- Software tools cannot fix physical damage. Symptoms of physical drive failure include:
  - Clicking, grinding, or buzzing noises.
  - Device disconnecting repeatedly or dropping off USB bus.
  - Read timeouts and escalating I/O device errors (`ERROR_DEVICE_NOT_CONNECTED`, `ERROR_CRC`).
  - Freezing the entire operating system when sector reads are attempted.

> [!CAUTION]
> **WARNING: STOP IMMEDIATELY ON PHYSICAL FAILURE**
> Running software scans on a physically degrading drive rapidly grinds the read heads and destroys the magnetic media or flash controller.
> If your drive is making unusual noises or failing to respond, **DISCONNECT IT IMMEDIATELY** and send it to a professional cleanroom data recovery lab.

---

## 3. The 5-Step Recovery Safety Checklist

Before running any recovery operation, follow these golden rules to avoid permanent data loss:

1. **Stop Using the Device Immediately:**
   Do not save new files, browse the web, or install software onto the affected drive. Every second of disk activity risks overwriting deleted files.
2. **Never Format or Run CHKDSK:**
   Never format the drive, create new partitions, or run Windows `chkdsk`. CHKDSK attempts to make the filesystem structurally consistent by truncating orphaned clusters and deleting corrupted directory entries, destroying recoverable data in the process.
3. **Acquire a Raw Disk Image First:**
   Always use RecoverX's **Disk Imaging** tool (`DiskImagingPage` in the desktop GUI or `recoverx image` in the CLI) to clone the entire drive into a raw `.raw`/`.img` image file before performing extensive carving scans. Scans can then be performed risk-free against the disk image without stressing the original media.
4. **Enforce Separate Destination:**
   Never recover files onto the same drive or physical disk you are recovering from. RecoverX strictly enforces this rule and blocks any destination on the same physical disk.
5. **Seek Professional Services for Hardware Damage:**
   If the drive has bad sectors, severe read errors, or mechanical issues, use multi-pass imaging with scraping disabled (`--no-scrape`) to acquire as many good sectors as possible, or refer the device to a cleanroom recovery laboratory.
