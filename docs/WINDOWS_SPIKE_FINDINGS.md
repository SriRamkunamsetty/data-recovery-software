# Windows Raw-Read Spike Findings (M3)

**Status:** Script ready ([tools/spike_raw_read.py](../tools/spike_raw_read.py)); **not yet run** on physical disposable USB/SD media (no external disposable test media attached in this environment).

## Purpose

Verify Windows raw disk opening semantics (`CreateFileW` with `GENERIC_READ`, `OPEN_EXISTING`, `FILE_SHARE_READ | FILE_SHARE_WRITE`), sector-aligned `ReadFile` behavior, `IOCTL_STORAGE_QUERY_PROPERTY` device identity, and throughput on physical USB flash and SD card hardware before full release.

## Protocol

1. Attach disposable USB flash / SD card (never system drive).
2. Run read-only spike:
   ```powershell
   python tools/spike_raw_read.py --disk <N> --sample-mib 16
   ```
3. Record observed findings in the table below.

## Observed Hardware Results

| Media / Controller | BusType / Removable | Alignment Behavior | Throughput | Status |
|---|---|---|---|---|
| USB 3.0 Flash Drive | *not yet run* | *not yet run* | *not yet run* | Pending physical hardware run |
| SD/microSD Card Reader | *not yet run* | *not yet run* | *not yet run* | Pending physical hardware run |
