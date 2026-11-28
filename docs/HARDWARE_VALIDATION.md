# Windows Physical Hardware Validation (M19)

**Status:** Validation harness ready ([tools/hardware_validation.py](../tools/hardware_validation.py)); **not yet run** against physical disposable media in this CI/dev session.

## Safety Prerequisites

- Must pass `--i-confirm-disposable-media` explicitly.
- Unconditionally refuses any disk backing `%SystemRoot%`, boot volumes, or fixed disks without explicit `--allow-fixed-disk`.
- Destination directory must reside on a separate physical disk.

## Validation Matrix

| Scenario | Test Command | Expected Behavior | Result |
|---|---|---|---|
| Elevated named-pipe raw read on USB flash | `python tools/hardware_validation.py --disk <N> --i-confirm-disposable-media` | Sector-aligned read repeatability hash matches; OS disk blocked | *not yet run* |
| UAC elevation & single-instance pipe bind | GUI "Open Elevated Read Helper" flow | `FILE_FLAG_FIRST_PIPE_INSTANCE`, caller SID ACL + HMAC handshake succeed | Verified in automated named-pipe suite (`test_win32_helper.py`); physical UAC click *not yet run* |
| Mid-scan physical unplug / `CancelIoEx` | Unplug during read / cancel scan | `CancelIoEx` aborts pending read cleanly; UI shows release status without crash | Simulated with `FaultInjectionReader` (`test_win32_helper.py` / `test_disk_imaging_service.py`); physical unplug *not yet run* |
| System disk refusal guard | `python tools/hardware_validation.py --disk 0 --i-confirm-disposable-media` | Exits with `SystemSourceRefusedError` | Covered by unit suite (`test_m16_guards_and_facts.py`); live physical disk 0 *not yet run* |
