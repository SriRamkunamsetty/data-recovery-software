"""M26 Carving engine throughput and memory benchmark script.

Constructs a deterministic synthetic image with known valid payloads and sparse/noise
padding, then benchmarks single-threaded vs parallel read-ahead scanning.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from recoverx.carving.scanner import CarvingScanner  # noqa: E402
from recoverx.infrastructure.storage.image import DiskImageReader  # noqa: E402


def _make_sample_jpeg() -> bytes:
    # Minimal valid SOI + APP0 + SOF0 + SOS + entropy + EOI
    sof0 = b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + sof0 + sos + b"\x12\x34\x56\x78" + b"\xff\xd9"


def _make_sample_png() -> bytes:
    import struct
    import zlib

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    idat = chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    iend = chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


def _make_sample_pdf() -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
        b"xref\n0 2\n0000000000 65535 f \n0000000009 00000 n \n"
        b"trailer\n<< /Size 2 /Root 1 0 R >>\nstartxref\n50\n%%EOF\n"
    )


def run_benchmark(size_mib: int, workers: int) -> dict[str, object]:
    """Create temporary benchmark image and measure carving throughput + accuracy."""
    total_bytes = size_mib * 1024 * 1024
    payloads = [
        ("jpg", _make_sample_jpeg(), 64 * 1024),
        ("png", _make_sample_png(), 512 * 1024),
        ("pdf", _make_sample_pdf(), min(total_bytes - 4096, 2 * 1024 * 1024)),
    ]
    expected_hashes: dict[int, tuple[str, str, int]] = {}

    with tempfile.TemporaryDirectory() as td:
        img_path = Path(td) / "bench.img"
        with open(img_path, "wb") as f:
            f.truncate(total_bytes)
            for ext, data, off in payloads:
                if off + len(data) <= total_bytes:
                    f.seek(off)
                    f.write(data)
                    expected_hashes[off] = (ext, hashlib.sha256(data).hexdigest(), len(data))

        tracemalloc.start()
        t0 = time.perf_counter()
        with DiskImageReader(img_path) as dev:
            scanner = CarvingScanner(workers=workers)
            found = scanner.scan(dev)
        dt = max(1e-6, time.perf_counter() - t0)
        _cur, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    matched = 0
    for off, (ext, sha, sz) in expected_hashes.items():
        if any(
            c.source_offset == off
            and c.extension == ext
            and c.size_bytes == sz
            and c.sha256_hash == sha
            for c in found
        ):
            matched += 1

    return {
        "size_mib": size_mib,
        "workers": workers,
        "elapsed_seconds": round(dt, 4),
        "throughput_mib_s": round(size_mib / dt, 2),
        "peak_memory_mib": round(peak_mem / (1024 * 1024), 2),
        "expected_files": len(expected_hashes),
        "matched_files": matched,
        "total_candidates": len(found),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="RecoverX carving performance benchmark (M26)")
    parser.add_argument("--size-mib", type=int, default=64, help="Benchmark image size in MiB")
    parser.add_argument("--workers", type=int, default=1, help="Validation worker count")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args()

    res = run_benchmark(args.size_mib, args.workers)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(
            f"Carving benchmark ({res['size_mib']} MiB, workers={res['workers']}): "
            f"{res['elapsed_seconds']}s -> {res['throughput_mib_s']} MiB/s | "
            f"peak_mem={res['peak_memory_mib']} MiB | "
            f"matched={res['matched_files']}/{res['expected_files']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
