"""Read-only disk image block device implementation."""

import hashlib
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO

from recoverx.domain.device import DeviceIdentity, StorageDevice
from recoverx.domain.enums import DeviceTriageStatus
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)
from recoverx.infrastructure.storage.ewf import EwfContainerReader, open_ewf_container
from recoverx.infrastructure.storage.vhd import DynamicVhdReader, open_vhd_container


class DiskImageReader(ReadOnlyBlockDevice):
    """Memory-safe, bounds-checked reader for disk images.

    Opens raw disk images (.img, .raw, .dd, .bin), Fixed/Dynamic VHD containers,
    and EWF v1 (.e01/.E01) containers strictly in read-only binary mode.
    Exposes no write, truncate, or flush APIs.
    """

    def __init__(
        self,
        image_path: str | Path,
        logical_sector_size: int = 512,
        physical_sector_size: int = 512,
        vendor: str = "Virtual",
        product: str = "DiskImage",
        serial: str = "",
        custom_metadata: Mapping[str, str] | None = None,
    ) -> None:
        self._path = Path(image_path).resolve()
        if not self._path.exists():
            raise FileNotFoundError(f"Disk image file not found: {self._path}")
        if not self._path.is_file():
            raise ValueError(f"Path is not a regular file: {self._path}")

        # Open strictly in read-only binary mode
        self._handle: BinaryIO | None = open(self._path, "rb")  # noqa: SIM115

        # Explicit safety assertion: ensure handle is strictly not writable
        if self._handle.writable():
            self._handle.close()
            self._handle = None
            raise PermissionError("Disk image handle must be read-only.")

        raw_size = os.path.getsize(self._path)
        self._ewf_reader: EwfContainerReader | None = None
        self._vhd_dynamic: DynamicVhdReader | None = None
        self._size_bytes = raw_size
        self._logical_sector_size = logical_sector_size
        self._physical_sector_size = physical_sector_size
        self._is_closed = False
        self._io_lock = threading.Lock()

        try:
            triage_label, ewf_reader, vhd_dynamic = self._detect_container(
                raw_size, logical_sector_size
            )
            self._ewf_reader = ewf_reader
            self._vhd_dynamic = vhd_dynamic
            if ewf_reader is not None:
                self._size_bytes = ewf_reader.logical_size
                if logical_sector_size == 512:
                    self._logical_sector_size = ewf_reader.bytes_per_sector
            elif vhd_dynamic is not None:
                self._size_bytes = vhd_dynamic.logical_size

            # Read logical sector 0 for fingerprint hash
            sector0_hash = ""
            if self._size_bytes >= self._logical_sector_size:
                sector0 = self._read_logical_bytes(0, self._logical_sector_size)
                if len(sector0) == self._logical_sector_size:
                    sector0_hash = hashlib.sha256(sector0).hexdigest()
        except Exception:
            if self._ewf_reader is not None:
                self._ewf_reader.close_siblings()
            if not self._handle.closed:
                self._handle.close()
            self._handle = None
            self._is_closed = True
            raise

        # Derive serial or disk identifier from path/hash if empty
        disk_id = f"IMG-{hashlib.sha256(str(self._path).encode()).hexdigest()[:8].upper()}"
        device_serial = serial or disk_id

        self._identity = DeviceIdentity(
            vendor=vendor,
            product=product,
            serial=device_serial,
            capacity_bytes=self._size_bytes,
            logical_sector_size=self._logical_sector_size,
            physical_sector_size=self._physical_sector_size,
            disk_identifier=disk_id,
            sector0_hash=sector0_hash,
            is_serial_synthetic_or_generic=serial == "",
        )

        self._device_info = StorageDevice(
            identity=self._identity,
            bus_type="VirtualImage",
            physical_disk_number=None,
            drive_letters=(),
            is_removable=True,
            is_read_only=True,
            triage_status=DeviceTriageStatus.SUPPORTED_FILESYSTEM,
            triage_notes=f"{triage_label}: {self._path.name}",
            last_io_error=None,
            source_path=str(self._path),
        )

    def _detect_container(
        self, raw_size: int, logical_sector_size: int
    ) -> tuple[str, EwfContainerReader | None, DynamicVhdReader | None]:
        """Detect E01, Fixed/Dynamic/Differencing VHD, or raw image format."""
        assert self._handle is not None
        ewf_reader = open_ewf_container(self._path, self._handle, raw_size)
        if ewf_reader is not None:
            return "E01 forensic image", ewf_reader, None

        vhd = open_vhd_container(
            self._handle,
            file_size=raw_size,
            sector_size=logical_sector_size,
        )
        if vhd is not None:
            self._size_bytes = vhd.logical_size
            label = "Dynamic VHD image" if vhd.dynamic is not None else "Fixed VHD image"
            return label, None, vhd.dynamic

        return "Disk image", None, None

    def _read_logical_bytes(self, offset: int, length: int) -> bytes:
        """Read logical bytes from the active container or raw image (caller holds _io_lock)."""
        assert self._handle is not None
        if self._ewf_reader is not None:
            return self._ewf_reader.read_at_unlocked(offset, length)
        if self._vhd_dynamic is not None:
            return self._vhd_dynamic.read_at_unlocked(self._handle, offset, length)

        try:
            self._handle.seek(offset)
            data = self._handle.read(length)
        except OSError as exc:
            raise DeviceReadError(f"I/O error reading at offset {offset}: {exc}") from exc

        if len(data) != length:
            raise DeviceReadError(
                f"Short read at offset {offset}: requested {length} bytes, got {len(data)}"
            )
        return data

    @property
    def path(self) -> Path:
        """Absolute canonical path to the disk image."""
        return self._path

    @property
    def identity(self) -> DeviceIdentity:
        return self._identity

    @property
    def device_info(self) -> StorageDevice:
        return self._device_info

    @property
    def size_bytes(self) -> int:
        return self._size_bytes

    @property
    def logical_sector_size(self) -> int:
        return self._logical_sector_size

    @property
    def is_closed(self) -> bool:
        return self._is_closed or self._handle is None or self._handle.closed

    def read_at(self, offset: int, length: int) -> bytes:
        """Perform a bounds-checked, read-only read from the disk image."""
        self.validate_bounds(offset, length)

        if length == 0:
            return b""

        with self._io_lock:
            if self.is_closed or self._handle is None:
                raise DeviceClosedError("Disk image reader is closed.")
            return self._read_logical_bytes(offset, length)

    def close(self) -> None:
        """Close the underlying file handle(s) cleanly and idempotently."""
        with self._io_lock:
            if not self._is_closed:
                if self._ewf_reader is not None:
                    self._ewf_reader.close_siblings()
                if self._handle is not None and not self._handle.closed:
                    self._handle.close()
                self._is_closed = True
                self._handle = None
