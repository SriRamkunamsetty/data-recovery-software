"""Forensic validator for PDF (Portable Document Format) files."""

import hashlib
import re

from recoverx.carving.validators.base import FormatValidator, ValidationResult
from recoverx.domain.enums import CandidateStatus
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice

_PDF_MAGIC = b"%PDF-"
_PDF_EOF = b"%%EOF"
_STARTXREF_RE = re.compile(rb"startxref\s+(\d+)\s+%%EOF", re.IGNORECASE)


class PdfValidator(FormatValidator):
    """Validates PDF documents by inspecting header, startxref, and %%EOF markers."""

    @property
    def format_name(self) -> str:
        return "PDF"

    @property
    def default_extension(self) -> str:
        return "pdf"

    @property
    def magic_bytes(self) -> bytes:
        return _PDF_MAGIC

    def validate(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_search_bytes: int = 100 * 1024 * 1024,  # 100 MiB max PDF
    ) -> ValidationResult:
        max_len = min(device.size_bytes - header_offset, max_search_bytes)
        if max_len < 10:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=max_len,
                extension=self.default_extension,
                notes="Too short for PDF document",
            )

        try:
            magic = device.read_at(header_offset, 5)
        except DeviceReadError:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Read error on PDF header",
            )

        if magic != _PDF_MAGIC:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Invalid PDF magic signature",
            )

        # Stream forward in chunks to locate %%EOF markers, respecting incremental updates
        # while stopping immediately if a second %PDF- document or null slack begins.
        chunk_size = 64 * 1024
        curr_offset = header_offset
        last_valid_eof_offset: int | None = None
        hit_next_pdf_at: int | None = None

        overlap = 256  # Overlap to avoid splitting %%EOF, startxref, or %PDF- across boundaries
        prev_tail = b""

        while curr_offset - header_offset < max_len:
            bytes_left = max_len - (curr_offset - header_offset)
            to_read = min(chunk_size, bytes_left)
            try:
                chunk = device.read_at(curr_offset, to_read)
            except DeviceReadError:
                break

            if not chunk:
                break

            base_off = curr_offset - len(prev_tail)
            combined = prev_tail + chunk

            # Stop before any subsequent %PDF- header so distinct PDFs are never swallowed
            pdf_search_start = 5 if curr_offset == header_offset else max(0, len(prev_tail) - 4)
            next_pdf_idx = combined.find(_PDF_MAGIC, pdf_search_start)
            if next_pdf_idx != -1:
                hit_next_pdf_at = base_off + next_pdf_idx
                combined = combined[:next_pdf_idx]

            # If we already validated an %%EOF, verify the bytes immediately following it look
            # like an incremental update (ASCII PDF tokens) rather than null/binary slack.
            if last_valid_eof_offset is not None and not self._has_incremental_continuation(
                combined, base_off, last_valid_eof_offset
            ):
                break

            # Search for %%EOF occurrences in this window
            search_pos = 0
            stop_after_eof = False
            while True:
                eof_pos = combined.find(_PDF_EOF, search_pos)
                if eof_pos == -1:
                    break

                window_start = max(0, eof_pos - 256)
                preceding_text = combined[window_start : eof_pos + 5]
                has_xref_marker = bool(
                    _STARTXREF_RE.search(preceding_text)
                    or b"trailer" in preceding_text
                    or b"xref" in preceding_text
                )

                if has_xref_marker:
                    end_idx = eof_pos + 5
                    while end_idx < len(combined) and combined[end_idx] in (b"\r"[0], b"\n"[0]):
                        end_idx += 1

                    file_offset = base_off + end_idx
                    if last_valid_eof_offset is None:
                        last_valid_eof_offset = file_offset
                    else:
                        # Only accept subsequent %%EOF if incremental update evidence is present
                        if (
                            b"/Prev" in preceding_text
                            or b"trailer" in preceding_text
                            or b"xref" in preceding_text
                        ):
                            last_valid_eof_offset = file_offset

                    if (
                        last_valid_eof_offset == file_offset
                        and end_idx < len(combined)
                        and not self._has_incremental_continuation(
                            combined, base_off, last_valid_eof_offset
                        )
                    ):
                        stop_after_eof = True
                        break

                search_pos = eof_pos + 5

            if stop_after_eof or hit_next_pdf_at is not None:
                break

            curr_offset += len(chunk)
            prev_tail = chunk[-overlap:] if len(chunk) >= overlap else chunk

        if last_valid_eof_offset is not None and last_valid_eof_offset > header_offset:
            total_size = last_valid_eof_offset - header_offset
            range_hasher = self._hash_range(device, header_offset, total_size)
            return ValidationResult(
                status=CandidateStatus.STRUCTURE_VALIDATED,
                size_bytes=total_size,
                extension=self.default_extension,
                sha256=range_hasher.hexdigest() if range_hasher else None,
                notes="Valid PDF structure with verified startxref and %%EOF",
            )

        # Header was matched but no valid %%EOF found
        trunc_size = (hit_next_pdf_at - header_offset) if hit_next_pdf_at is not None else max_len
        return ValidationResult(
            status=CandidateStatus.TRUNCATED,
            size_bytes=trunc_size,
            extension=self.default_extension,
            notes="PDF header found but missing valid %%EOF",
        )

    def _has_incremental_continuation(
        self, combined: bytes, base_off: int, eof_offset: int
    ) -> bool:
        """Check whether bytes right after %%EOF are whitespace/ASCII PDF update tokens."""
        rel = eof_offset - base_off
        if rel < 0 or rel >= len(combined):
            return True  # Need next chunk to inspect bytes after EOF
        idx = rel
        while idx < len(combined) and combined[idx] in (0x09, 0x0A, 0x0D, 0x20):
            idx += 1
        if idx >= len(combined):
            return True  # Only whitespace seen so far in this chunk
        first_byte = combined[idx]
        # Null padding or non-ASCII control/binary bytes indicate end of PDF document
        return 0x20 <= first_byte <= 0x7E

    def _hash_range(
        self, device: ReadOnlyBlockDevice, offset: int, length: int
    ) -> "hashlib._Hash | None":
        hasher = hashlib.sha256()
        chunk_size = 64 * 1024
        curr = offset
        while curr < offset + length:
            to_read = min(chunk_size, (offset + length) - curr)
            try:
                data = device.read_at(curr, to_read)
            except DeviceReadError:
                return None
            hasher.update(data)
            curr += len(data)
        return hasher
