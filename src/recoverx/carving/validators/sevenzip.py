"""Forensic validator for 7-Zip (.7z) archive containers."""

import hashlib
import struct
import zlib

from recoverx.carving.validators.base import FormatValidator, ValidationResult
from recoverx.config import AppConfig
from recoverx.domain.enums import CandidateStatus
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice

_SEVENZIP_MAGIC = b"7z\xbc\xaf'\x1c"
_CHUNK_SIZE = 64 * 1024


class SevenZipValidator(FormatValidator):
    """Structural validator for 7-Zip archives verifying StartHeaderCRC and NextHeaderCRC."""

    @property
    def format_name(self) -> str:
        return "7Z"

    @property
    def default_extension(self) -> str:
        return "7z"

    @property
    def magic_bytes(self) -> bytes:
        return _SEVENZIP_MAGIC

    def validate(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_search_bytes: int = 500 * 1024 * 1024,  # 500 MiB limit
    ) -> ValidationResult:
        """Validate 32-byte 7z signature header, StartHeaderCRC, bounds, and NextHeaderCRC."""
        if header_offset < 0 or header_offset >= device.size_bytes:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Offset out of device bounds",
            )

        avail = device.size_bytes - header_offset
        try:
            hdr = device.read_at(header_offset, min(32, avail))
        except DeviceReadError:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Read error reading 7z signature header",
            )

        if len(hdr) < 6:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=len(hdr),
                extension=self.default_extension,
                notes="Insufficient bytes for 7z magic",
            )

        if hdr[:6] != _SEVENZIP_MAGIC:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=6,
                extension=self.default_extension,
                notes="Invalid 7z signature magic",
            )

        if len(hdr) < 32:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=len(hdr),
                extension=self.default_extension,
                notes="Truncated 32-byte 7z signature header",
            )

        major_ver, minor_ver, start_hdr_crc, next_hdr_off, next_hdr_size, next_hdr_crc = (
            struct.unpack("<BBIQQI", hdr[6:32])
        )

        computed_start_crc = zlib.crc32(hdr[12:32]) & 0xFFFFFFFF
        if computed_start_crc != start_hdr_crc:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=32,
                extension=self.default_extension,
                notes=(
                    f"7z StartHeaderCRC mismatch: expected 0x{start_hdr_crc:08X}, "
                    f"got 0x{computed_start_crc:08X}"
                ),
            )

        max_declared = AppConfig().max_declared_file_size_bytes
        size_ceiling = min(max_search_bytes, max_declared)
        if next_hdr_off > size_ceiling or next_hdr_size > size_ceiling - next_hdr_off:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=min(avail, max_search_bytes),
                extension=self.default_extension,
                notes="7z NextHeaderOffset/Size exceeds search limit",
            )

        total_size = 32 + next_hdr_off + next_hdr_size
        if total_size > size_ceiling:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=min(avail, max_search_bytes),
                extension=self.default_extension,
                notes=f"7z declared size {total_size} exceeds search limit",
            )

        if header_offset + total_size > device.size_bytes:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=avail,
                extension=self.default_extension,
                notes=f"Truncated 7z archive (expected {total_size} B, got {avail} B)",
            )

        # Verify NextHeaderCRC over [header_offset + 32 + next_hdr_off, header_offset + total_size)
        next_crc_ok = self._verify_crc32(
            device, header_offset + 32 + next_hdr_off, next_hdr_size, next_hdr_crc
        )
        if next_crc_ok is None:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=avail,
                extension=self.default_extension,
                notes="Read error verifying 7z NextHeaderCRC",
            )
        if not next_crc_ok:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=total_size,
                extension=self.default_extension,
                notes=f"7z NextHeaderCRC mismatch (expected 0x{next_hdr_crc:08X})",
            )

        sha256 = self._compute_sha256(device, header_offset, total_size)
        return ValidationResult(
            status=CandidateStatus.STRUCTURE_VALIDATED,
            size_bytes=total_size,
            extension=self.default_extension,
            sha256=sha256,
            notes=f"Valid 7z archive v{major_ver}.{minor_ver} ({total_size} B)",
        )

    def _verify_crc32(
        self,
        device: ReadOnlyBlockDevice,
        offset: int,
        length: int,
        expected_crc: int,
    ) -> bool | None:
        crc = 0
        pos = 0
        while pos < length:
            step = min(_CHUNK_SIZE, length - pos)
            try:
                chunk = device.read_at(offset + pos, step)
            except DeviceReadError:
                return None
            if len(chunk) < step:
                return None
            crc = zlib.crc32(chunk, crc)
            pos += len(chunk)
        return (crc & 0xFFFFFFFF) == expected_crc

    def _compute_sha256(self, device: ReadOnlyBlockDevice, offset: int, length: int) -> str | None:
        hasher = hashlib.sha256()
        pos = 0
        while pos < length:
            step = min(_CHUNK_SIZE, length - pos)
            try:
                chunk = device.read_at(offset + pos, step)
            except DeviceReadError:
                return None
            if len(chunk) < step:
                return None
            hasher.update(chunk)
            pos += len(chunk)
        return hasher.hexdigest()
