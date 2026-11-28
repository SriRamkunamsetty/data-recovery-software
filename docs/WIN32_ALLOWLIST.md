# Win32 Storage API & IOCTL Allowlist

Only the Win32 API calls and IOCTL control codes listed below may be used against physical disks or volumes in `src/recoverx/infrastructure/storage/win32/` (`CLAUDE.md` Rule 9).

Any call or IOCTL not listed here is strictly forbidden at both runtime (`api.py`) and static source check (`tests/safety/test_win32_safety.py`). Extensions require an explicit `docs/DECISIONS.md` ADR explaining why the call cannot mutate device or volume state.

## 1. Approved Win32 Functions (Device & Volume Handles)

| Function | Approved Scope | Forbidden Counterparts |
|---|---|---|
| `CreateFileW` | Device/volume open with `desired_access == GENERIC_READ`, `creation_disposition == OPEN_EXISTING`, approved `share_mode`, validated `\\.\PhysicalDriveN` or `\\.\X:` path. | Any write/delete/metadata access (`GENERIC_WRITE`, `GENERIC_ALL`, `FILE_WRITE_DATA`, `FILE_APPEND_DATA`, `DELETE`, `WRITE_DAC`, `WRITE_OWNER`), `CREATE_ALWAYS`, `TRUNCATE_EXISTING`. |
| `ReadFile` | Read-only buffer transfer on approved handle. | `WriteFile` on any disk/volume handle (only framed IPC pipe handles in `helper/` may write IPC responses). |
| `SetFilePointerEx` | Read seek positioning (`FILE_BEGIN`). | Any end-of-file mutation (`SetEndOfFile`). |
| `DeviceIoControl` | Strictly limited to Section 2 IOCTL allowlist below. | Any unlisted IOCTL or `FSCTL_*`. |
| `CancelIoEx` | Cancelling pending/hung reads during user abort. | — |
| `CloseHandle` | Closing opened handles idempotently. | — |
| `GetVolumeInformationW` | Querying read-only volume serial & filesystem name (`FAT32`, `NTFS`, etc.). | `SetVolumeLabelW`. |
| `GetWindowsDirectoryW` / `GetSystemDirectoryW` | Identifying the active Windows OS / boot drive to enforce system-disk refusal. | — |

## 2. Approved IOCTL Control Codes

| IOCTL Name | Hex Code | Justification (Read-Only Guarantee) |
|---|---|---|
| `IOCTL_DISK_GET_DRIVE_GEOMETRY` | `0x00070000` | Queries read-only legacy geometry/sector size metadata. |
| `IOCTL_DISK_GET_DRIVE_GEOMETRY_EX` | `0x000700A0` | Queries read-only extended geometry, sector size, and disk size. |
| `IOCTL_DISK_GET_LENGTH_INFO` | `0x0007405C` | Queries exact read-only byte capacity. |
| `IOCTL_STORAGE_GET_DEVICE_NUMBER` | `0x002D1080` | Maps volume handle to backing `PhysicalDriveN`. |
| `IOCTL_STORAGE_QUERY_PROPERTY` | `0x002D1400` | Queries read-only vendor, product, serial, `BusType`, and `RemovableMedia`. |
| `IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS` | `0x00560000` | Maps volume letters to underlying physical disk numbers for separation checks. |
| `IOCTL_DISK_GET_DRIVE_LAYOUT_EX` | `0x00070050` | Reserved for read-only partition layout inspection (no write/set layout). |

## 3. Explicitly Forbidden Controls

- `FSCTL_LOCK_VOLUME`
- `FSCTL_DISMOUNT_VOLUME`
- `IOCTL_DISK_SET_DRIVE_LAYOUT` / `IOCTL_DISK_SET_DRIVE_LAYOUT_EX`
- `IOCTL_DISK_FORMAT_TRACKS` / `IOCTL_DISK_DELETE_DRIVE_LAYOUT`
