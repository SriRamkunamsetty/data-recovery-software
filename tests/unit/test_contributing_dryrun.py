"""Dry-run test verifying the validator authoring workflow documented in CONTRIBUTING.md."""

from __future__ import annotations

from pathlib import Path

from recoverx.carving.registry import SignatureRegistry
from recoverx.carving.scanner import CarvingScanner
from recoverx.carving.validators.base import FormatValidator, ValidationResult
from recoverx.domain.enums import CandidateStatus
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice
from recoverx.infrastructure.storage.image import DiskImageReader


class _CustomTlvValidator(FormatValidator):
    """Minimal TLV container validator matching CONTRIBUTING.md instructions."""

    @property
    def format_name(self) -> str:
        return "CTLV"

    @property
    def default_extension(self) -> str:
        return "ctlv"

    @property
    def magic_bytes(self) -> bytes:
        return b"CTLV\x01\x00"

    def validate(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_search_bytes: int = 64 * 1024,
    ) -> ValidationResult:
        head = device.read_at(header_offset, 8)
        payload_len = int.from_bytes(head[6:8], "little")
        total = 8 + payload_len + 4
        if header_offset + total > device.size_bytes:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=device.size_bytes - header_offset,
                extension=self.default_extension,
                notes="Truncated TLV trailer",
            )
        tail = device.read_at(header_offset + total - 4, 4)
        status = (
            CandidateStatus.STRUCTURE_VALIDATED
            if tail == b"END!"
            else CandidateStatus.SIGNATURE_MATCHED
        )
        return ValidationResult(
            status=status,
            size_bytes=total,
            extension=self.default_extension,
        )


def test_contributing_validator_authoring_dryrun(tmp_path: Path) -> None:
    """Verify a newly authored FormatValidator plugs cleanly into SignatureRegistry."""
    reg = SignatureRegistry()
    val = _CustomTlvValidator()
    reg.register(val.magic_bytes, val)

    payload = b"CTLV\x01\x00" + (5).to_bytes(2, "little") + b"HELLO" + b"END!"
    img = tmp_path / "custom.img"
    blob = bytearray(64 * 1024)
    blob[4096 : 4096 + len(payload)] = payload
    img.write_bytes(bytes(blob))

    with DiskImageReader(img) as dev:
        cands = CarvingScanner(registry=reg).scan(dev)

    assert len(cands) == 1
    assert cands[0].extension == "ctlv"
    assert cands[0].status == CandidateStatus.STRUCTURE_VALIDATED
    assert cands[0].size_bytes == len(payload)
