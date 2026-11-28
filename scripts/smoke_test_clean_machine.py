"""Clean-Machine Smoke Test Script for RecoverX.

Designed to execute on a target Windows 10/11 x64 test machine to verify that:
1. The packaged executable (or Python environment) launches cleanly without missing dependencies.
2. CLI subcommands (--help, --version, scan, recover, partitions, image, gui) work as expected.
3. Destination safety enforcement prevents writing to unsafe destinations.
4. Out-of-process preview sandbox runs safely without hanging.
5. End-to-end scanning and extraction succeeds on synthetic media (JPEG, 7z, fixed VHD).
6. Optional offscreen GUI creation check instantiates MainWindow cleanly.
"""

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path


def _build_minimal_jpeg() -> bytes:
    return (
        b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        b"\xff\xdb\x00C\x00"
        + (b"\x01" * 64)
        + b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
        b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xbf\x00"
        b"\xff\xd9"
    )


def _build_minimal_7z() -> bytes:
    next_hdr = b"\x00"
    next_hdr_crc = zlib.crc32(next_hdr) & 0xFFFFFFFF
    start_hdr_body = struct.pack("<QQI", 0, len(next_hdr), next_hdr_crc)
    start_hdr_crc = zlib.crc32(start_hdr_body) & 0xFFFFFFFF
    return b"7z\xbc\xaf'\x1c" + struct.pack("<BBI", 0, 4, start_hdr_crc) + start_hdr_body + next_hdr


def _build_fixed_vhd_footer() -> bytes:
    footer = bytearray(512)
    footer[0:8] = b"conectix"
    struct.pack_into(">I", footer, 60, 2)  # Disk Type = 2 (Fixed hard disk)
    return bytes(footer)


class SmokeTestRunner:
    def __init__(self, target_cmd: list[str], *, check_gui: bool = False) -> None:
        self.cmd = target_cmd
        self.check_gui = check_gui
        self.results: list[tuple[str, bool, str]] = []
        self.temp_dir = Path(tempfile.mkdtemp(prefix="recoverx_smoke_"))

    def cleanup(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def run_check(self, name: str, test_fn: object) -> bool:
        start = time.perf_counter()
        try:
            test_fn()  # type: ignore[operator]
            elapsed = time.perf_counter() - start
            self.results.append((name, True, f"Passed ({elapsed:.2f}s)"))
            print(f"  [PASS] {name} ({elapsed:.2f}s)")
            return True
        except Exception as exc:
            elapsed = time.perf_counter() - start
            self.results.append((name, False, f"FAILED: {exc}"))
            print(f"  [FAIL] {name} ({elapsed:.2f}s): {exc}")
            return False

    def test_version(self) -> None:
        res = subprocess.run(
            [*self.cmd, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Return code {res.returncode}: {res.stderr}")
        if "1.0.0" not in res.stdout:
            raise RuntimeError(f"Expected version 1.0.0, got: {res.stdout.strip()}")

    def test_help(self) -> None:
        res = subprocess.run(
            [*self.cmd, "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Return code {res.returncode}: {res.stderr}")
        for subcommand in ["scan", "recover", "partitions", "image", "gui"]:
            if subcommand not in res.stdout:
                raise RuntimeError(f"Missing subcommand '{subcommand}' in help output")

    def test_preview_sandbox_worker(self) -> None:
        # Construct valid 1x1 PNG image with proper CRC32 and zlib IDAT
        buf = bytearray(b"\x89PNG\r\n\x1a\n")
        ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
        ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data)
        buf.extend(struct.pack(">I4s", len(ihdr_data), b"IHDR"))
        buf.extend(ihdr_data)
        buf.extend(struct.pack(">I", ihdr_crc))

        raw_scanline = b"\x00\xff\x00\x00"
        idat_data = zlib.compress(raw_scanline)
        idat_crc = zlib.crc32(b"IDAT" + idat_data)
        buf.extend(struct.pack(">I4s", len(idat_data), b"IDAT"))
        buf.extend(idat_data)
        buf.extend(struct.pack(">I", idat_crc))

        iend_crc = zlib.crc32(b"IEND")
        buf.extend(struct.pack(">I4s", 0, b"IEND"))
        buf.extend(struct.pack(">I", iend_crc))

        res = subprocess.run(
            [*self.cmd, "preview-worker", "--ext=png", "--max-dim=512"],
            input=bytes(buf),
            capture_output=True,
            timeout=10,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Worker returncode {res.returncode}: {res.stderr.decode()}")
        out_json = json.loads(res.stdout.decode("utf-8").strip())
        if not out_json.get("success"):
            raise RuntimeError(f"Worker reported error: {out_json.get('error')}")

    def test_destination_safety(self) -> None:
        img_path = self.temp_dir / "safe_test.raw"
        img_path.write_bytes(b"\x00" * 1024 * 1024)

        res = subprocess.run(
            [*self.cmd, "recover", str(img_path), str(self.temp_dir)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0:
            raise RuntimeError(
                "Destination safety guard failed to block recovery to source folder!"
            )

    def test_scan_and_recovery(self) -> None:
        img_dir = self.temp_dir / "source_media"
        img_dir.mkdir(exist_ok=True)
        img_path = img_dir / "synthetic_test.img"
        dest_path = self.temp_dir / "recovered_output"
        dest_path.mkdir(exist_ok=True)

        mbr = bytearray(512)
        mbr[510:512] = b"\x55\xaa"

        jpeg_data = _build_minimal_jpeg()
        sevenzip_data = _build_minimal_7z()
        payload = bytearray(1024 * 64)
        payload[0:512] = mbr
        payload[2048 : 2048 + len(jpeg_data)] = jpeg_data
        payload[8192 : 8192 + len(sevenzip_data)] = sevenzip_data
        img_path.write_bytes(payload)

        res = subprocess.run(
            [*self.cmd, "scan", str(img_path), "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Scan failed (code {res.returncode}): {res.stderr}")

        scan_out = json.loads(res.stdout)
        if not isinstance(scan_out, list) or len(scan_out) < 2:
            raise RuntimeError(f"Expected >=2 candidates (JPEG + 7z), got: {res.stdout}")

        exts = {c.get("extension") for c in scan_out}
        if "jpg" not in exts or "7z" not in exts:
            raise RuntimeError(f"Expected jpg and 7z candidates, got extensions: {exts}")

        statuses = {c.get("extension"): c.get("status") for c in scan_out}
        if statuses.get("jpg") != "Structure validated":
            raise RuntimeError(f"Expected 'Structure validated' for JPEG, got: {statuses}")
        if statuses.get("7z") != "Structure validated":
            raise RuntimeError(f"Expected 'Structure validated' for 7z, got: {statuses}")

        res_rec = subprocess.run(
            [*self.cmd, "recover", str(img_path), str(dest_path), "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res_rec.returncode != 0:
            raise RuntimeError(f"Recovery failed (code {res_rec.returncode}): {res_rec.stderr}")

        rec_files = list(dest_path.rglob("*.jpg"))
        if not rec_files:
            raise RuntimeError(f"No recovered .jpg file found in {dest_path}")

    def test_fixed_vhd_scan(self) -> None:
        vhd_dir = self.temp_dir / "vhd_media"
        vhd_dir.mkdir(exist_ok=True)
        vhd_path = vhd_dir / "fixed_test.vhd"

        payload = bytearray(1024 * 64)
        payload[510:512] = b"\x55\xaa"
        jpeg_data = _build_minimal_jpeg()
        payload[4096 : 4096 + len(jpeg_data)] = jpeg_data
        vhd_path.write_bytes(bytes(payload) + _build_fixed_vhd_footer())

        res = subprocess.run(
            [*self.cmd, "scan", str(vhd_path), "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Fixed VHD scan failed (code {res.returncode}): {res.stderr}")
        scan_out = json.loads(res.stdout)
        if not any(
            c.get("extension") == "jpg" and c.get("status") == "Structure validated"
            for c in scan_out
        ):
            raise RuntimeError(f"Expected Structure validated JPEG in fixed VHD: {scan_out}")

    def test_gui_offscreen_smoke(self) -> None:
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        if len(self.cmd) >= 3 and self.cmd[1:] == ["-m", "recoverx.cli"]:
            code = (
                "from PySide6.QtWidgets import QApplication;"
                "from recoverx.infrastructure.persistence.db import DatabaseManager;"
                "from recoverx.infrastructure.storage.resolver import FakeVolumeIdentityResolver;"
                "from recoverx.presentation.main_window import MainWindow;"
                "from recoverx.services.device_triage_service import DeviceTriageService;"
                "from recoverx.services.report_service import ReportService;"
                "from recoverx.services.session_service import SessionService;"
                "import tempfile;"
                "app = QApplication([]);"
                "td = tempfile.mkdtemp();"
                "db = DatabaseManager(td + '/smoke.db');"
                "res = FakeVolumeIdentityResolver();"
                "win = MainWindow(SessionService(db, res), DeviceTriageService(), "
                "ReportService(), res);"
                "win.show(); app.processEvents(); win.close(); db.close()"
            )
            res = subprocess.run(
                [self.cmd[0], "-c", code],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if res.returncode != 0:
                raise RuntimeError(f"GUI offscreen smoke failed: {res.stderr}")
            return

        proc = subprocess.Popen(
            [*self.cmd, "gui"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            time.sleep(2.0)
            rc = proc.poll()
            if rc is not None:
                _, err = proc.communicate(timeout=2)
                raise RuntimeError(f"GUI exited prematurely with code {rc}: {err}")
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)

    def run_all(self) -> int:
        print("=== Starting RecoverX Clean-Machine Smoke Tests ===")
        print(f"Target Command: {' '.join(self.cmd)}")
        print(f"Working Temp:   {self.temp_dir}")
        print()

        self.run_check("CLI --version check", self.test_version)
        self.run_check("CLI --help and subcommand listing", self.test_help)
        self.run_check("Preview sandbox worker subprocess", self.test_preview_sandbox_worker)
        self.run_check("Destination safety invariant", self.test_destination_safety)
        self.run_check("End-to-end carving & recovery (JPEG+7z)", self.test_scan_and_recovery)
        self.run_check("Fixed VHD container scan", self.test_fixed_vhd_scan)
        if self.check_gui:
            self.run_check("Offscreen GUI creation smoke check", self.test_gui_offscreen_smoke)

        print()
        print("=== Smoke Test Results Summary ===")
        all_passed = True
        for name, passed, details in self.results:
            status = "PASS" if passed else "FAIL"
            print(f"  [{status}] {name:<40} : {details}")
            if not passed:
                all_passed = False

        self.cleanup()
        return 0 if all_passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="RecoverX Clean-Machine Smoke Test")
    parser.add_argument(
        "--exe",
        help="Path to packaged recoverx.exe (defaults to dist/recoverx/recoverx.exe if present).",
    )
    parser.add_argument(
        "--python",
        action="store_true",
        help="Force running against Python module (python -m recoverx.cli) even if dist/ exists.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Also run an offscreen Qt MainWindow creation smoke check.",
    )
    args = parser.parse_args()

    if args.python:
        cmd = [sys.executable, "-m", "recoverx.cli"]
    elif args.exe:
        cmd = [str(Path(args.exe).resolve())]
    else:
        default_dist_exe = Path("dist/recoverx/recoverx.exe")
        if default_dist_exe.exists():
            cmd = [str(default_dist_exe.resolve())]
        else:
            cmd = [sys.executable, "-m", "recoverx.cli"]

    runner = SmokeTestRunner(cmd, check_gui=args.gui)
    return runner.run_all()


if __name__ == "__main__":
    sys.exit(main())
