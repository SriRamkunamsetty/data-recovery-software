"""Turns discovered devices into display rows using only facts we actually know."""

from __future__ import annotations

from dataclasses import dataclass

from recoverx.infrastructure.storage.win32.discovery import DiscoveredWindowsDevice


def format_size(size_bytes: int) -> str:
    """Human-readable binary size."""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    value = float(size_bytes)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024.0
        if value < 1024.0:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} PiB"


@dataclass(frozen=True)
class DeviceRow:
    """Display model for one physical device."""

    name: str
    path: str
    capacity: str
    bus: str
    filesystems: str
    kind: str
    status: str
    tone: str
    note: str
    selectable: bool
    device: DiscoveredWindowsDevice


def describe(dev: DiscoveredWindowsDevice) -> DeviceRow:
    """Describe a discovered device; unknown properties are shown as Unknown, never guessed."""
    name = f"{dev.vendor} {dev.product}".strip() or f"Physical drive {dev.physical_disk_number}"
    has_size = dev.capacity_bytes > 0
    if dev.requires_elevation or (not dev.can_open_direct and not has_size):
        status, tone, selectable = "Needs administrator", "warn", True
        note = (
            "Windows needs administrator access to read this device. "
            "RecoverX will ask before opening it."
        )
    elif not has_size:
        status, tone, selectable = "No media", "neutral", False
        note = "Windows reports no media or 0 bytes. Software cannot recover from this."
    else:
        status, tone, selectable = "Ready", "ok", True
        note = ""
    if has_size and dev.is_removable is False:
        note = "Fixed disk. Make sure this is not your Windows system drive before scanning."
        tone = "warn" if status == "Ready" else tone
    kind_label = (
        "Unknown"
        if dev.is_removable is None
        else ("Removable" if dev.is_removable else "Fixed disk")
    )
    return DeviceRow(
        name=name,
        path=dev.device_path,
        capacity=format_size(dev.capacity_bytes) if has_size else "Unknown",
        bus=dev.bus_type or "Unknown",
        filesystems="/".join(dev.filesystem_types) if dev.filesystem_types else "Unknown",
        kind=kind_label,
        status=status,
        tone=tone,
        note=note,
        selectable=selectable,
        device=dev,
    )
