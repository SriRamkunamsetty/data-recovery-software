"""Forensic validator for ZIP, OOXML (DOCX/XLSX/PPTX/VSDX/XPS), ODF (ODT/ODS/ODP), and EPUB."""

import hashlib
import struct
import zlib

from recoverx.carving.validators.base import FormatValidator, ValidationResult
from recoverx.config import AppConfig
from recoverx.domain.enums import CandidateStatus
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice

_ZIP_LOCAL_HEADER_MAGIC = b"PK\x03\x04"
_ZIP_CENTRAL_DIR_MAGIC = b"PK\x01\x02"
_ZIP_EOCD_MAGIC = b"PK\x05\x06"
_ZIP64_LOCATOR_MAGIC = b"PK\x06\x07"

# Zip-bomb protection ceilings (avoid instantiating AppConfig at module import time)
_MAX_CENTRAL_ENTRIES = 100_000
_MAX_UNCOMPRESSED_RATIO = 200.0


class ZipValidator(FormatValidator):
    """Validates ZIP archives, parses EOCD, and classifies OOXML/ODF/EPUB documents."""

    def __init__(self, max_entries: int | None = None) -> None:
        self._max_entries = max_entries

    def _effective_max_entries(self) -> int:
        if self._max_entries is not None:
            return self._max_entries
        return AppConfig().max_zip_entries

    @property
    def format_name(self) -> str:
        return "ZIP/Office"

    @property
    def default_extension(self) -> str:
        return "zip"

    @property
    def magic_bytes(self) -> bytes:
        return _ZIP_LOCAL_HEADER_MAGIC

    def validate(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_search_bytes: int = 100 * 1024 * 1024,  # 100 MiB max ZIP
    ) -> ValidationResult:
        max_len = min(device.size_bytes - header_offset, max_search_bytes)
        if max_len < 22:  # 22 is minimum empty ZIP size (EOCD alone)
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=max_len,
                extension=self.default_extension,
                notes="Too short for ZIP structure",
            )

        try:
            magic = device.read_at(header_offset, 4)
        except DeviceReadError:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Read error on ZIP local header",
            )

        if magic != _ZIP_LOCAL_HEADER_MAGIC:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Invalid ZIP local header magic",
            )

        max_entries = self._effective_max_entries()
        matched = self._locate_valid_eocd(device, header_offset, max_len, max_entries)
        if matched is None:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=max_len,
                extension=self.default_extension,
                notes="ZIP local header found but missing matching End of Central Directory (EOCD)",
            )

        (
            eocd_rel_offset,
            total_entries,
            comment_len,
            is_cd_valid,
            entry_names,
            mimetype_info,
            exceeded_entries,
        ) = matched

        total_file_size = min(eocd_rel_offset + 22 + comment_len, max_len)

        if exceeded_entries:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=total_file_size,
                extension=self.default_extension,
                notes=f"Exceeded safe central directory entry limit: {total_entries}",
            )

        mimetype_value: str | None = None
        if mimetype_info is not None:
            mimetype_value = self._read_mimetype_entry(
                device, header_offset, max_len, mimetype_info
            )

        extension = self._classify_archive(entry_names, mimetype_value)
        hasher = self._hash_range(device, header_offset, total_file_size)

        status = (
            CandidateStatus.STRUCTURE_VALIDATED
            if is_cd_valid
            else CandidateStatus.SIGNATURE_MATCHED
        )
        return ValidationResult(
            status=status,
            size_bytes=total_file_size,
            extension=extension,
            sha256=hasher.hexdigest() if hasher else None,
            notes=f"ZIP archive with {total_entries} entries, classified as {extension.upper()}",
        )

    def _locate_valid_eocd(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_len: int,
        max_entries: int,
    ) -> tuple[int, int, int, bool, list[str], tuple[int, int, int] | None, bool] | None:
        """Scan forward for an EOCD record whose Central Directory matches `header_offset`."""
        chunk_size = 64 * 1024
        curr = header_offset
        overlap = 4
        prev_tail = b""

        while curr - header_offset < max_len:
            to_read = min(chunk_size, max_len - (curr - header_offset))
            try:
                chunk = device.read_at(curr, to_read)
            except DeviceReadError:
                break
            if not chunk:
                break

            base_off = curr - len(prev_tail)
            combined = prev_tail + chunk
            pos = 0
            while True:
                pos = combined.find(_ZIP_EOCD_MAGIC, pos)
                if pos == -1:
                    break
                eocd_rel = (base_off + pos) - header_offset
                if eocd_rel >= 0 and eocd_rel + 22 <= max_len:
                    checked = self._validate_eocd_candidate(
                        device, header_offset, max_len, eocd_rel, max_entries
                    )
                    if checked is not None:
                        return checked
                pos += 4

            curr += len(chunk)
            prev_tail = chunk[-overlap:] if len(chunk) >= overlap else chunk

        return None

    def _validate_eocd_candidate(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_len: int,
        eocd_rel_offset: int,
        max_entries: int,
    ) -> tuple[int, int, int, bool, list[str], tuple[int, int, int] | None, bool] | None:
        """Verify an EOCD candidate structurally belongs to the ZIP starting at `header_offset`."""
        try:
            eocd_data = device.read_at(header_offset + eocd_rel_offset, 22)
        except DeviceReadError:
            return None
        if len(eocd_data) < 22:
            return None

        (
            _,
            _disk_num,
            _cd_disk,
            _entries_disk,
            total_entries,
            cd_size,
            cd_offset,
            comment_len,
        ) = struct.unpack("<4sHHHHIIH", eocd_data)

        if eocd_rel_offset + 22 + comment_len > max_len:
            return None

        # Central directory must immediately precede EOCD (or precede ZIP64 locator)
        cd_end = cd_offset + cd_size
        if cd_end > eocd_rel_offset:
            return None
        if cd_end != eocd_rel_offset:
            has_zip64 = False
            if eocd_rel_offset >= 20:
                try:
                    loc = device.read_at(header_offset + eocd_rel_offset - 20, 4)
                    has_zip64 = loc == _ZIP64_LOCATOR_MAGIC
                except DeviceReadError:
                    has_zip64 = False
            if not has_zip64:
                return None

        if total_entries > max_entries:
            return (eocd_rel_offset, total_entries, comment_len, False, [], None, True)

        if total_entries == 0 or cd_size < 46:
            return None

        is_cd_valid, entry_names, has_origin_lh, mimetype_info, ratio_ok = (
            self._parse_central_directory(
                device, header_offset + cd_offset, cd_size, total_entries, max_entries
            )
        )
        if not has_origin_lh:
            return None

        if not ratio_ok:
            return (eocd_rel_offset, total_entries, comment_len, False, entry_names, None, False)

        if not is_cd_valid:
            return None

        return (
            eocd_rel_offset,
            total_entries,
            comment_len,
            True,
            entry_names,
            mimetype_info,
            False,
        )

    def _parse_central_directory(
        self,
        device: ReadOnlyBlockDevice,
        cd_absolute_offset: int,
        cd_size: int,
        total_entries: int,
        max_entries: int,
    ) -> tuple[bool, list[str], bool, tuple[int, int, int] | None, bool]:
        """Walk central directory records to collect filenames, origin link, and mimetype info."""
        try:
            cd_data = device.read_at(cd_absolute_offset, cd_size)
        except DeviceReadError:
            return (False, [], False, None, True)

        names: list[str] = []
        pos = 0
        count = 0
        total_uncompressed = 0
        total_compressed = 0
        has_origin_lh = False
        mimetype_info: tuple[int, int, int] | None = None

        while pos < len(cd_data) and count < total_entries:
            if count >= max_entries:
                return (False, names, has_origin_lh, mimetype_info, True)
            if cd_data[pos : pos + 4] != _ZIP_CENTRAL_DIR_MAGIC:
                break

            if pos + 46 > len(cd_data):
                break

            (
                _,
                _,
                _,
                _,
                comp_method,
                _,
                _,
                _,
                comp_size,
                uncomp_size,
                name_len,
                extra_len,
                comment_len,
                _,
                _,
                _,
                local_hdr_off,
            ) = struct.unpack("<4sHHHHHHIIIHHHHHII", cd_data[pos : pos + 46])

            if local_hdr_off == 0:
                has_origin_lh = True

            total_compressed += comp_size
            total_uncompressed += uncomp_size

            name_start = pos + 46
            name_end = name_start + name_len
            if name_end <= len(cd_data):
                file_name = cd_data[name_start:name_end].decode("utf-8", errors="replace")
                names.append(file_name)
                if file_name == "mimetype":
                    mimetype_info = (comp_method, comp_size, local_hdr_off)

            pos += 46 + name_len + extra_len + comment_len
            count += 1

        # Check zip bomb ratio
        if total_compressed > 0 and (
            total_uncompressed / total_compressed > _MAX_UNCOMPRESSED_RATIO
        ):
            return (False, names, has_origin_lh, mimetype_info, False)

        return (count == total_entries, names, has_origin_lh, mimetype_info, True)

    def _read_mimetype_entry(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_len: int,
        mimetype_info: tuple[int, int, int],
    ) -> str | None:
        """Read and decode the `mimetype` entry payload for ODF vs EPUB distinction."""
        comp_method, comp_size, local_hdr_off = mimetype_info
        if comp_size == 0 or comp_size > 256 or local_hdr_off + 30 > max_len:
            return None
        try:
            lfh = device.read_at(header_offset + local_hdr_off, 30)
        except DeviceReadError:
            return None
        if len(lfh) < 30 or lfh[:4] != _ZIP_LOCAL_HEADER_MAGIC:
            return None
        name_len, extra_len = struct.unpack("<HH", lfh[26:30])
        data_rel = local_hdr_off + 30 + name_len + extra_len
        if data_rel + comp_size > max_len:
            return None
        try:
            raw = device.read_at(header_offset + data_rel, comp_size)
        except DeviceReadError:
            return None
        if comp_method == 0:
            payload = raw
        elif comp_method == 8:
            try:
                payload = zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                return None
        else:
            return None
        return payload.decode("ascii", errors="ignore").strip().lower()

    def _classify_archive(self, entry_names: list[str], mimetype_value: str | None) -> str:
        """Classify archive into docx/xlsx/pptx/vsdx/xps, odt/ods/odp, epub, or zip."""
        if mimetype_value:
            if mimetype_value == "application/epub+zip":
                return "epub"
            if mimetype_value.startswith("application/vnd.oasis.opendocument.spreadsheet"):
                return "ods"
            if mimetype_value.startswith("application/vnd.oasis.opendocument.presentation"):
                return "odp"
            if mimetype_value.startswith("application/vnd.oasis.opendocument.text"):
                return "odt"
            if mimetype_value.startswith("application/vnd.oasis.opendocument."):
                return "odt"

        has_content_types = any(name == "[Content_Types].xml" for name in entry_names)
        if has_content_types:
            if any(name.startswith("word/") for name in entry_names):
                return "docx"
            if any(name.startswith("xl/") for name in entry_names):
                return "xlsx"
            if any(name.startswith("ppt/") for name in entry_names):
                return "pptx"
            if any(name.startswith("visio/") for name in entry_names):
                return "vsdx"
            if any(
                name == "FixedDocumentSequence.fdseq"
                or name.lower().endswith((".fdseq", ".fdoc", ".fpage"))
                for name in entry_names
            ):
                return "xps"
            return "zip"

        if "mimetype" in entry_names:
            if any(
                name == "META-INF/container.xml"
                or name.endswith(".opf")
                or name.startswith(("OEBPS/", "EPUB/"))
                for name in entry_names
            ):
                return "epub"
            if any(
                name in ("META-INF/manifest.xml", "content.xml", "styles.xml")
                for name in entry_names
            ):
                return "odt"
            return "epub"

        return "zip"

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
