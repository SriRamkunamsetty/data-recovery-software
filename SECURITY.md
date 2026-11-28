# Security Policy and Threat Model

RecoverX is designed to operate safely in forensic environments and handle untrusted, damaged, or adversarial data inputs without endangering the host system or compromising user privacy. See [`docs/THREAT_MODEL.md`](docs/THREAT_MODEL.md) for the detailed trust-boundary matrix.

---

## 1. Threat Model and Trust Boundaries

```
+--------------------------------------------------------------------------+
| UNTRUSTED EXTERNAL ENVIRONMENT                                           |
| (Damaged USB flash drives, SD cards, disk images, adversarial files)     |
+--------------------------------------------------------------------------+
                                    |
                    [Strict Read-Only Access Gate]
                    (GENERIC_READ / No writes / Bounds checked)
                                    v
+--------------------------------------------------------------------------+
| STANDARD PRIVILEGE APPLICATION BOUNDARY (asInvoker)                      |
|                                                                          |
|  [Filesystem & Carving Parsers]  --> Overflow-safe integer math          |
|  [Destination Safety Guard]      --> Enforces physical disk separation   |
|  [Path Sanitizer]                --> Neutralizes .. and reserved names   |
|                                                                          |
|       | (Untrusted candidate data)      | (Elevated disk handle requests)
|       v                                 v
|  +---------------------------+    +----------------------------------+   |
|  | Out-of-Process Preview    |    | Local Named Pipe IPC (RXH2)      |   |
|  | Sandbox (Killable worker) |    | (\\.\pipe\rxh2_<random>)         |   |
|  +---------------------------+    +----------------------------------+   |
+---------------------------------------------------|----------------------+
                                                    | UAC "runas" Elevation
                                                    v
                                    +----------------------------------+
                                    | ELEVATED READ HELPER PROCESS     |
                                    | (Read-only, identity-verified)   |
                                    +----------------------------------+
```

### A. Untrusted Inputs
- Any data read from a storage device or disk image is treated as potentially adversarial.
- Filesystems may contain intentional corruptions, recursive directory loops, torn writes, or crafted partition boundaries.
- **Defenses:**
  - Strict bounds validation on all header sizes, cluster counts, and record offsets, backed by `AppConfig` ceilings (`max_fat_chain_length`, `max_directory_entries`, `max_mft_records`, `max_data_runs_per_attr`, `max_gpt_partitions`, `max_zip_entries`, `max_declared_file_size_bytes`).
  - Recursion depth limits and cycle detection when reconstructing directory paths.
  - Integer overflow prevention using Python's arbitrary-precision integers and explicit length checks before allocating memory.
  - No unsafe deserialization (the `pickle` module is completely prohibited; only typed JSON and strict binary structs are used).

### B. Untrusted File Previews
- Opening or decoding untrusted files (e.g. malformed JPEGs, crafted PDFs, corrupted ZIP archives) inside the main application could trigger memory corruption vulnerabilities in media codecs.
- **Defenses:**
  - All preview decoding is isolated inside a dedicated child subprocess (`PreviewSandbox`).
  - Worker processes run with a stripped environment (`TEMP`-isolated profile paths), a `10 MiB` input cap, an `8 MiB` stdout cap, pre-decode `QImageReader` dimension/allocation limits (`16,384 px` / `32M` pixels / `64 MiB`), and a `5.0s` timeout (`AppConfig.preview_timeout_seconds`).
  - On Windows, the child runs inside a Win32 Job Object enforcing process memory limit (`256 MiB`), single active process (`ActiveProcessLimit=1`), UI restrictions (`BasicUIRestrictions`), and kill-on-close (with `RLIMIT_AS` on POSIX). (Note: the worker uses the same user token without an explicit restricted-SID token on Windows.)
  - If a worker crashes, hangs, or fails decoding, it is killed safely and the candidate receives `Unverified` with a factual reason string. Only successful sandbox decoding sets `Preview validated` (`CLAUDE.md` Rule 7, enforced statically by `tests/safety/test_status_model_safety.py`).

### C. Elevation Boundary (Least Privilege)
- RecoverX GUI and core recovery engines run at standard user level (`asInvoker`).
- Administrative privileges are required on Windows only to acquire low-level `CreateFileW` handles to physical block devices (`\\.\PhysicalDriveX`).
- **Defenses:**
  - Elevation is isolated to a standalone, minimal read helper service (`ElevatedReadHelperService`, `RXH2` protocol).
  - Communication uses binary length-prefixed framing (`RXH2`, no base64/JSON) over a private random 128-bit pipe (`\\.\pipe\rxh2_<random>`) created with `FILE_FLAG_FIRST_PIPE_INSTANCE`, `PIPE_REJECT_REMOTE_CLIENTS`, single instance (`nMaxInstances=1`), caller-SID ACL, `GetNamedPipeClientProcessId` + SID verification, `SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS` on client connect, and a 256-bit HMAC-SHA256 `AUTH` session secret.
  - `OPEN` accepts only validated physical disk identity attributes and re-enumerates disks inside the helper (refusing system/boot/page-file disks and unconfirmed fixed disks). It never accepts a client-supplied path, caps `READ` requests at 1 MiB, supports non-blocking `CancelIoEx`, and auto-terminates on parent exit or idle timeout.

### D. Data Privacy and Zero Network Access
- RecoverX performs data recovery locally.
- **Network Invariant:** The core recovery engine contains zero networking calls. It does not transmit telemetry, analytics, file hashes, filenames, or recovered data to any external server.
- The software requires no internet connection to function.

---

## 2. Destination Safety and Write Protection

- **Read-Only Source Invariant:** `ReadOnlyBlockDevice` and `WindowsRawDeviceReader` never request `GENERIC_WRITE` access or issue modifying `DeviceIoControl` commands (`FSCTL_LOCK_VOLUME`, `FSCTL_DISMOUNT_VOLUME`).
- **Physical Disk Separation:** `validate_destination_directory` verifies that the target path and `work_directory` (`%LOCALAPPDATA%\RecoverX` by default) do not share a volume or physical disk with the source medium.
- **Safe Staging:** Recovered files are staged to `.recoverx_tmp_*.part` temporary files, flushed with `os.fsync()`, independently re-read from disk to verify SHA-256, and atomically finalized with `os.replace`.
- **Path Sanitization:** Filenames are sanitized to neutralize all 22 Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1-9`, `LPT1-9`), Alternate Data Streams (`:`), illegal characters, and directory traversal sequences (`../`).

---

## 3. Reporting a Vulnerability

If you discover a security vulnerability or data-integrity issue in RecoverX:
1. **Do not disclose the issue publicly.**
2. Send a detailed report with reproduction steps to the security team or open a private security advisory on the GitHub repository:
   - GitHub Security Advisory: https://github.com/SriRamkunamsetty/data-recovery-software/security/advisories
3. Include:
   - Operating system and version.
   - Exact steps or synthetic image file triggering the behavior.
   - Impact assessment (e.g., denial-of-service, sandbox bypass, memory exhaustion).
4. The team will acknowledge receipt within 48 hours and coordinate a coordinated disclosure timeline.
