# RecoverX User Manual & Operation Guide

RecoverX is a local-first, forensic-grade data recovery tool for Windows 10 and 11 x64, engineered specifically for removable media (USB flash drives, SD cards, external HDDs) and disk image files (`.raw`, `.img`, `.dd`, `.bin`, and fixed `.vhd`).

---

## 1. Quick Start Walkthrough

```
[1. Select Source] ---> [2. Acquire Image] ---> [3. Scan Media] ---> [4. Preview Files] ---> [5. Recover Data]
(USB / .raw / .vhd)    (Safety First)          (Quick or Deep)      (Sandboxed Decoder)   (Separate Disk)
```

### Step 1: Launching RecoverX
- **Desktop Application:** Double-click the `RecoverX` desktop shortcut or launch `recoverx.exe gui`.
- **Command-Line Interface:** Open Command Prompt or PowerShell and type `recoverx --help`.

### Step 2: Device Selection & Health Check
1. Navigate to the **Devices** page from the left sidebar.
2. RecoverX lists connected physical drives with their vendor, capacity, bus type, and partition/filesystem hints (showing `"Unknown"` if a property cannot be read safely). Active OS/boot/pagefile disks are refused unconditionally; fixed non-removable disks require explicit confirmation.
3. Select a physical device and click **Check device**. RecoverX opens the device read-only and runs a quick health check. If raw physical access requires administrator privileges, Windows prompts via UAC to launch the isolated `RXH2` elevated read helper.
4. *Alternatively:* Switch to **Disk image file** (or drag-and-drop a file) to open an existing `.img`, `.raw`, `.dd`, `.bin`, `.vhd` (fixed or dynamic), or `.e01` (`EVF` v1) image. (Differencing `.vhd` chains and encrypted/EWF2 `.Ex01` containers are unsupported.)

### Step 3: The Golden Rule — Image First (`DiskImagingPage` / `recoverx image`)
If you suspect physical wear, bad sectors, or unstable USB connections:
1. Open the **Disk Imaging** page (`DiskImagingPage`) in the sidebar (or run `recoverx image` in CLI).
2. Select your source media and choose a destination `.raw`/`.img` path on a **separate physical drive** with sufficient free space.
3. RecoverX executes a 3-pass ddrescue-style acquisition (**Copy** -> **Trim** -> **Scrape**) with `.map` and `.badsectors.json` tracking and resume support.
4. Perform all subsequent recovery scans against the resulting `.raw` image file to protect the original drive from fatigue.

### Step 4: Configuring and Running a Scan
1. Click **Continue to scan options** to choose a scan mode:
   - **Quick scan:** Reads partition tables (MBR/GPT), searches for lost volumes, and walks FAT12/16/32, exFAT, NTFS (including `LZNT1`-compressed streams), and ext4 directory metadata to recover deleted files with original names and folder structures.
   - **Deep scan:** Runs everything in Quick scan plus full-device sector signature carving across all **12 format validators** (`7Z`, `BMP`, `GIF`, `JPEG`, `MP3`, `MP4/MOV/HEIC/AVIF/CR3`, `PDF`, `PNG`, `RAW/TIFF`, `SQLite`, `WAV/AVI/WEBP`, `ZIP/OOXML/ODT/ODS/ODP/EPUB`).
2. Toggle **Search for lost partitions** or **Enable deep signature carving** under Advanced options if desired, then click **Start scan**.

### Step 5: Filtering and Sandboxed File Previews
1. Review discovered files on the **Recovery Results** page, including each item's factual `CandidateStatus` (`Metadata recovered`, `Signature matched`, `Structure validated`, `Preview validated`, `Truncated`, `Unverified`, etc.) and separate `AllocationState`.
2. Filter candidates by file category, status, or filename search.
3. Select a candidate and click **Preview**.
4. The file (up to `10 MiB` input cap with a `5.0s` timeout) is decoded inside an isolated out-of-process sandbox (`PreviewSandbox`):
   - Image previews (auto-downscaled to `4096px` max with pre-decode bomb limits) and EXIF metadata.
   - Audio/video container dimensions and codec metadata.
   - SQLite database schemas and sample table rows.
   - PDF/OOXML/ODF text snippets, ZIP/7z entry listings, and safe text/hex samples.
   - Only real decoded previews inside the sandbox earn `Preview validated`.

### Step 6: Safe Recovery Extraction
1. Select the files you want to restore and click **Recover selected**.
2. **Choose Destination:** Select a folder on a **separate physical disk**. RecoverX blocks any destination sharing a volume or physical disk with the source.
3. **Collision Policy:** Choose **Rename** (`filename (1).ext`), **Skip**, or **Never overwrite**.
4. RecoverX stages each file to a `.recoverx_tmp_*.part` file, flushes with `fsync`, verifies SHA-256 via independent disk re-read, and atomically finalizes with `os.replace`.

### Step 7: Exporting Forensic Reports
- Open **Reports** and click **Export HTML** or **Export JSON**.
- Reports record device serial numbers, pre- and post-scan Sector 0 SHA-256 hashes, unreadable sector counts, format breakdowns, recovery results, and per-candidate `Status`, `Method`, `AllocationState`, and SHA-256 digests.

---

## 2. Command-Line Interface (CLI) Reference

RecoverX provides a scriptable CLI for headless workflows and forensic triage.

### Scan a Disk Image or Device
```bash
recoverx scan C:\forensics\usb_dump.raw
```
*Options:*
- `--json`: Output discovered candidates as structured JSON.
- `--no-carve`: Perform metadata & lost-volume recovery only (skip carving).
- `--include-active`: Include active non-deleted files in scan output.
- `--workers <N>`: Concurrent validation workers during carving (default: `1`).
- `--fragment-reassembly`: Enable bi-fragment gap reassembly for JPEG and MP4/MOV.
- `--chunk-size <bytes>`: Carving buffer size (default: `1 MiB`).
- `--overlap <bytes>`: Carving overlap buffer size (default: `64 KiB`).
- `--allow-fixed-disk`: Explicitly confirm opening a non-removable fixed disk.
- `--work-dir <path>`: Validate separation of custom work directory from source.

### Recover Files to a Destination
```bash
recoverx recover C:\forensics\usb_dump.raw D:\recovered_files --collision-policy rename
```
*Options:*
- `--collision-policy [rename|skip|never_overwrite]`: File collision behavior.
- `--include-active`: Recover both active and deleted files.
- `--json`: Output per-file recovery outcomes as JSON.
- `--allow-fixed-disk`: Explicitly confirm opening a non-removable fixed disk.

### Analyze Partition Tables
```bash
recoverx partitions C:\forensics\usb_dump.raw --json
```
*Options:* `--json`, `--allow-fixed-disk`.

### Acquire Multi-Pass Disk Image
```bash
recoverx image \\.\PhysicalDrive1 D:\images\drive1_backup.raw
```
*Options:*
- `--block-size <bytes>`: Copy pass read block size (default: `64 KiB`).
- `--retries <N>`: Scrape retries for unreadable sectors (default: `0`).
- `--delay <seconds>`: Delay between scrape retries (default: `0.0`).
- `--resume`: Resume an interrupted imaging session from its `.map` file.
- `--no-trim`: Skip the Trim pass.
- `--no-scrape`: Skip the Scrape pass.
- `--no-hash`: Skip SHA-256 computation of the destination image.
- `--allow-fixed-disk`: Explicitly confirm opening a non-removable fixed disk.
- `--json`: Output acquisition summary as JSON.

### Export Forensic Report
```bash
recoverx report --session-id <ID> --out D:\reports\audit.html
```
*Options:* `--session-id`, `--out`, `--format [auto|json|html]`, `--db <path>`, `--json`.

---

## 3. Troubleshooting & FAQ

### Q: Why does my USB drive say "Needs administrator" or "Access Denied"?
- **Cause:** Windows requires administrative privileges to open raw block device handles (`\\.\PhysicalDriveX`).
- **Solution:** Select the drive on the **Devices** page and click **Check device**, then approve the Windows UAC prompt to start the isolated `RXH2` elevated read helper.

### Q: Why does RecoverX refuse to recover to my selected destination?
- **Cause:** RecoverX enforces **strict destination separation** (`CLAUDE.md` Rule 2). You cannot save recovered files, disk images, or the work directory onto any volume on the same physical disk as the source device.
- **Solution:** Connect an external drive or choose a folder on a different internal SSD/HDD.

### Q: Can RecoverX recover files from a BitLocker drive?
- If the BitLocker drive is locked (`-FVE-FS-`), RecoverX detects the encryption header and blocks scanning. Unlock the drive in Windows first using your recovery password or key, or image the unlocked volume where applicable.

### Q: Why are EFS-encrypted NTFS files marked `Unverified` / `Unrecoverable`?
- RecoverX decompresses NTFS `LZNT1` compressed files automatically, while explicitly refusing EFS-encrypted (`$LOGGED_UTILITY_STREAM` / `FILE_ATTRIBUTE_ENCRYPTED`) streams without user keys rather than emitting ciphertext bytes.

### Q: Can RecoverX recover overwritten or TRIMmed files?
- No software can reconstruct data physically overwritten by new writes or cleared by SSD/flash TRIM commands. See [RECOVERY_LIMITATIONS.md](RECOVERY_LIMITATIONS.md) for details.
