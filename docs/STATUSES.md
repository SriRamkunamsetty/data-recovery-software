# RecoverX Candidate Statuses, Methods, and Allocation States

Every file candidate uses three separate, factual fields. None is a recovery probability (`CLAUDE.md` Rule 7).

## 1. Candidate Status (`CandidateStatus`)

| Status | Exactly when it is used |
|---|---|
| **Metadata recovered** | Filesystem metadata (name, size, start location) was found and the data location passes allocation checks. Content structure has not been validated. |
| **Signature matched** | Carving found a header signature. The structure was not walked end-to-end. |
| **Structure validated** | The format validator walked the whole structure without error and reached a valid end. Nothing was decoded. |
| **Preview validated** | The sandboxed preview actually decoded the content (`PreviewSandbox` success). Never set by a validator or filesystem parser alone. |
| **Partially readable** | Part of the file's byte range was unreadable (bad sectors) or the validator found damage in the middle while other parts parsed. |
| **Truncated** | The structure ends early (valid start, then data stops, is overwritten, or another file begins). |
| **Unverified** | No validator exists for the format, metadata/allocation is compromised, or validation/preview failed. A `status_reason` string is always attached. |
| **Recovery failed** | A recovery attempt was made and failed (read error, output size or SHA-256 mismatch, write error). |

## 2. Location Method (`RecoverySourceMethod`)

* **Metadata**: Located via filesystem directory/MFT metadata.
* **Carving**: Located via raw block-level signature scan.
* **Both**: Metadata entry matched cleanly with a raw carved extent at the same offset.
* **Reassembled**: Reconstructed by fragment-aware carving (M28).

## 3. Allocation State (`AllocationState`, filesystem recovery only)

* **Deleted and cluster chain assumed**: Entry marked deleted; clusters are unallocated and assumed intact sequentially/via runs.
* **Overwritten**: Target clusters are currently marked allocated to active data (`FAT`/`$Bitmap`/bitmap collision).
* **Unallocated**: Metadata points to zero-byte/freed record with no active cluster conflict.
* **Allocated (active file)**: Active live filesystem entry.
* **Damaged metadata**: Invalid cluster pointers, entry-set checksum failure, or corrupt MFT/directory record.
* **Unknown allocation**: Not determined (e.g., raw carved candidate without filesystem metadata).
* **Unrecoverable**: Unrecoverable metadata or data state (e.g., missing/zeroed critical extents).
