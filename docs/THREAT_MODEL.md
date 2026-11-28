# RecoverX Threat Model

This document defines the assets, threat actors, trust boundaries, and mandatory mitigations across RecoverX (`Phase 2 M14–M25`).

---

## 1. Protected Assets

| Asset | Criticality | Safety / Security Property |
|---|---|---|
| **Source storage media & disk images** | Critical | Strictly immutable and read-only by construction; zero write/modify/lock/dismount operations (`CLAUDE.md` Rule 1). |
| **System, boot & page-file disks** | Critical | Refused as recovery sources by default and separated from all output, DB, log, and temporary paths (`CLAUDE.md` Rules 2–3). |
| **Recovered destination files** | High | Never overwritten silently; sanitized against path traversal and Windows reserved names; verified against written bytes/SHA-256 (`CLAUDE.md` Rules 2, 4). |
| **Host OS & unelevated user account** | Critical | Protected against maliciously crafted filesystems/media payloads and local privilege escalation via the elevated read helper or preview worker (`CLAUDE.md` Rules 4, 11, 12). |

---

## 2. Threat Actors

1. **Malicious or severely corrupted disk image / memory card:** Crafted BPB/VBR/MFT/GPT headers, extreme run-list lengths, cyclic directory clusters, zip bombs, polyglot headers, or malformed images targeting parser memory/CPU or Qt image decoders.
2. **Local low-privilege process on Windows:** Attempts named-pipe squatting prior to helper startup, connecting to an elevated helper pipe to open arbitrary files/disks, or replaying/injecting pipe frames.
3. **Degraded or failing storage hardware:** Unresponsive I/O causing kernel/thread hangs, mid-read disconnect/device swap, capacity wraparound / fake-capacity flash controllers.
4. **Compromised build / dependency supply chain:** Unpinned transitive packages, vulnerable runtime libraries, unpinned GitHub Actions, or unsigned/tampered installers.

---

## 3. Trust Boundaries & Mitigations

| Trust Boundary | Unverified Input Crossing Boundary | Mandatory Mitigation | Implementing Milestone |
|---|---|---|---|
| **Source Block Device → Parsers / Carvers** | Raw sector bytes, cluster chains, MFT records, partition tables, embedded headers | Overflow-safe bounds checks; hard per-structure resource caps; structure-aware fuzzing & latency bounds; no `Preview validated` from parsers. | M15, M23, M24 |
| **Core App / CLI → Win32 Raw Storage API** | Device paths, access masks, IOCTL codes, device properties | Runtime allowlist in `win32_create_file` and `win32_device_io_control`; AST source-scan safety test; real `IOCTL_STORAGE_QUERY_PROPERTY` facts (`Unknown` fallback); system/boot/pagefile & fixed-disk refusals. | M16 |
| **Unelevated GUI / CLI ↔ Elevated Read Helper** | Pipe connections, `OPEN` parameters, `READ` lengths, raw sector replies | Random 128-bit pipe name, `FILE_FLAG_FIRST_PIPE_INSTANCE`, `PIPE_REJECT_REMOTE_CLIENTS`, caller-SID ACL + PID/SID check, per-session HMAC secret, `OPEN` by validated identity only (never path), binary framing + 1 MiB cap, parent-exit & idle timeout lifecycle. | M17, M18 |
| **Untrusted Candidate Bytes ↔ Preview Subprocess** | Arbitrary recovered file headers and payloads | Isolated subprocess with Windows Job Object (memory/process/UI limits, kill-on-close), restricted/low-IL token, stripped env, pre-decode `QImageReader` dimension/allocation checks; failure marks `Unverified`. | M15, M20 |
| **Recovery / Imaging Engine → Destination FS** | Candidate relative paths, sizes, concurrent destination targets | Case/separator-normalized `JobManager` lock checks; volume & disk separation (`work_directory` checked at startup/scan too); free space & FAT32 4 GiB pre-checks; atomic `.part` + `fsync` + post-write disk re-read hash verify. | M14, M16, M24 |
| **Developer / CI → Release Artifacts** | PyPI dependencies, GitHub Actions, installers | Hash-locked lockfile, `pip-audit`, SHA-pinned Actions, SBOM, checksums, Authenticode signing process. | M25 |
