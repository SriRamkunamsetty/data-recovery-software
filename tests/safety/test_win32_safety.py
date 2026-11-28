"""Static and runtime safety tests enforcing the Win32 API and IOCTL allowlist."""

from __future__ import annotations

import ast
import re
from pathlib import Path

FORBIDDEN_IDENTIFIERS = (
    "FSCTL_LOCK_VOLUME",
    "FSCTL_DISMOUNT_VOLUME",
    "IOCTL_DISK_SET_DRIVE_LAYOUT",
    "IOCTL_DISK_SET_DRIVE_LAYOUT_EX",
    "IOCTL_DISK_DELETE_DRIVE_LAYOUT",
    "IOCTL_DISK_FORMAT_TRACKS",
    "SetEndOfFile",
)

ALLOWED_IOCTLS = {
    "IOCTL_DISK_GET_DRIVE_GEOMETRY",
    "IOCTL_DISK_GET_DRIVE_GEOMETRY_EX",
    "IOCTL_DISK_GET_LENGTH_INFO",
    "IOCTL_DISK_GET_DRIVE_LAYOUT_EX",
    "IOCTL_STORAGE_GET_DEVICE_NUMBER",
    "IOCTL_STORAGE_QUERY_PROPERTY",
    "IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS",
}

_IOCTL_PATTERN = re.compile(r"\b(?:IOCTL|FSCTL)_[A-Z0-9_]+\b")


def scan_source_for_win32_violations(source_text: str, rel_path: str) -> list[str]:
    """Scan Python source text for forbidden Win32 operations or unallowlisted IOCTLs."""
    violations: list[str] = []

    for forbidden in FORBIDDEN_IDENTIFIERS:
        if forbidden in source_text:
            violations.append(f"{rel_path}: forbidden Win32 symbol '{forbidden}'")

    for match in _IOCTL_PATTERN.findall(source_text):
        if match not in ALLOWED_IOCTLS:
            violations.append(f"{rel_path}: unallowlisted IOCTL/FSCTL '{match}'")

    # Reject WriteFile usage anywhere in infrastructure/storage except framed named-pipe IPC
    is_pipe_ipc = "helper" in rel_path.replace("\\", "/")
    if not is_pipe_ipc and "WriteFile" in source_text:
        violations.append(f"{rel_path}: forbidden WriteFile reference outside helper pipe IPC")

    # Reject raw GENERIC_WRITE in storage modules except explicit safety assertions / helper pipes
    if not is_pipe_ipc and "GENERIC_WRITE" in source_text:
        tree = ast.parse(source_text)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "win32_create_file"
            ):
                src_seg = ast.get_source_segment(source_text, node) or ""
                if "GENERIC_WRITE" in src_seg:
                    violations.append(f"{rel_path}: win32_create_file called with GENERIC_WRITE")

    return violations


def test_storage_infrastructure_complies_with_win32_allowlist() -> None:
    """CLAUDE.md Rules 1 & 9: All modules under infrastructure/storage pass Win32 safety scan."""
    storage_root = (
        Path(__file__).resolve().parents[2] / "src" / "recoverx" / "infrastructure" / "storage"
    )
    all_violations: list[str] = []
    for py_file in storage_root.rglob("*.py"):
        rel = str(py_file.relative_to(storage_root))
        text = py_file.read_text(encoding="utf-8")
        all_violations.extend(scan_source_for_win32_violations(text, rel))

    assert not all_violations, "Win32 allowlist violations found:\n" + "\n".join(all_violations)


def test_win32_safety_scanner_rejects_bad_sample() -> None:
    """Acceptance check: deliberately unsafe sample fails the Win32 source scanner."""
    bad_sample = (
        "win32_device_io_control(handle, FSCTL_LOCK_VOLUME)\n"
        'kernel32.WriteFile(handle, b"wipe", 4, None, None)\n'
        "win32_create_file(path, GENERIC_READ | GENERIC_WRITE, 0, OPEN_EXISTING, 0)\n"
    )
    violations = scan_source_for_win32_violations(bad_sample, "win32/bad_device.py")
    assert any("FSCTL_LOCK_VOLUME" in v for v in violations)
    assert any("WriteFile" in v for v in violations)
    assert any("GENERIC_WRITE" in v for v in violations)
