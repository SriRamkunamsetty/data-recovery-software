"""TIFF and camera RAW (CR2, NEF, ARW, DNG) validator walking Image File Directories."""

import struct

from recoverx.carving.validators.base import FormatValidator, ValidationResult
from recoverx.config import AppConfig
from recoverx.domain.enums import CandidateStatus
from recoverx.infrastructure.storage.base import DeviceReadError, ReadOnlyBlockDevice

# TIFF field type sizes
TIFF_TYPE_SIZES = {
    1: 1,  # BYTE
    2: 1,  # ASCII
    3: 2,  # SHORT
    4: 4,  # LONG
    5: 8,  # RATIONAL
    6: 1,  # SBYTE
    7: 1,  # UNDEFINED
    8: 2,  # SSHORT
    9: 4,  # SLONG
    10: 8,  # SRATIONAL
    11: 4,  # FLOAT
    12: 8,  # DOUBLE
    13: 4,  # IFD (TIFF-EP / DNG SubIFDs)
}


class TiffRawValidator(FormatValidator):
    """Validator for TIFF and camera RAW files walking IFDs to determine true file size."""

    def __init__(self, target_format: str = "RAW") -> None:
        self._target_format = target_format.upper()

    @property
    def format_name(self) -> str:
        return self._target_format

    @property
    def default_extension(self) -> str:
        if self._target_format == "CR2":
            return "cr2"
        if self._target_format == "NEF":
            return "nef"
        if self._target_format == "ARW":
            return "arw"
        if self._target_format == "DNG":
            return "dng"
        return "tif"

    @property
    def magic_bytes(self) -> bytes:
        return b"II*\x00"

    def validate(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        max_search_bytes: int = 200 * 1024 * 1024,  # 200 MiB limit
    ) -> ValidationResult:
        """Walk TIFF Image File Directories (IFDs) and find maximum referenced extent."""
        if header_offset < 0 or header_offset >= device.size_bytes:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Offset out of device bounds",
            )

        try:
            head = device.read_at(header_offset, min(16, device.size_bytes - header_offset))
        except DeviceReadError:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=0,
                extension=self.default_extension,
                notes="Read error reading TIFF header",
            )

        if len(head) < 8:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=len(head),
                extension=self.default_extension,
                notes="Insufficient bytes for TIFF header",
            )

        byte_order_mark = head[:2]
        if byte_order_mark == b"II":
            endian = "<"
        elif byte_order_mark == b"MM":
            endian = ">"
        else:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=2,
                extension=self.default_extension,
                notes="Invalid TIFF byte order mark",
            )

        tiff_magic = struct.unpack(f"{endian}H", head[2:4])[0]
        if tiff_magic != 42:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=4,
                extension=self.default_extension,
                notes=f"Invalid TIFF magic number: {tiff_magic}",
            )

        # Detect Canon CR2: offset 8..12 contains b"CR\x02\x00"
        is_cr2 = False
        if len(head) >= 12 and head[8:12] == b"CR\x02\x00":
            is_cr2 = True

        first_ifd_offset = struct.unpack(f"{endian}I", head[4:8])[0]
        if first_ifd_offset < 8 or first_ifd_offset > max_search_bytes:
            return ValidationResult(
                status=CandidateStatus.SIGNATURE_MATCHED,
                size_bytes=8,
                extension=self.default_extension,
                notes=f"Invalid first IFD offset: {first_ifd_offset}",
            )

        limit_offset = min(device.size_bytes, header_offset + max_search_bytes)
        max_array_bytes = min(max_search_bytes, AppConfig().max_declared_file_size_bytes)
        max_extent = max(16, first_ifd_offset)
        ifd_queue: list[int] = [first_ifd_offset]
        seen_ifds: set[int] = set()
        ifds_walked = 0
        max_ifds = 64
        detected_make = ""
        is_dng = False

        # Walk IFD chains and SubIFDs
        while ifd_queue and ifds_walked < max_ifds:
            curr_ifd = ifd_queue.pop(0)
            if curr_ifd <= 0 or curr_ifd in seen_ifds:
                continue
            seen_ifds.add(curr_ifd)

            ifd_abs = header_offset + curr_ifd
            if ifd_abs + 2 > limit_offset:
                break

            try:
                count_bytes = device.read_at(ifd_abs, 2)
            except DeviceReadError:
                break

            if len(count_bytes) < 2:
                break

            num_entries = struct.unpack(f"{endian}H", count_bytes)[0]
            if num_entries == 0 or num_entries > 4096:
                continue

            ifd_size = 2 + (num_entries * 12) + 4
            if ifd_abs + ifd_size > limit_offset:
                max_extent = max(max_extent, curr_ifd + ifd_size)
                continue

            try:
                entries_data = device.read_at(ifd_abs + 2, num_entries * 12)
            except DeviceReadError:
                continue

            ifds_walked += 1
            max_extent = max(max_extent, curr_ifd + ifd_size)
            strip_offsets: list[int] = []
            strip_counts: list[int] = []
            jpeg_interchange_off: int | None = None
            jpeg_interchange_len: int | None = None

            # Parse entries
            for i in range(num_entries):
                entry = entries_data[i * 12 : (i + 1) * 12]
                tag, field_type, count, val_or_offset = struct.unpack(f"{endian}HHI4s", entry)
                type_size = TIFF_TYPE_SIZES.get(field_type, 1)
                data_size = count * type_size

                val_offset = struct.unpack(f"{endian}I", val_or_offset)[0]
                if data_size > 4 and val_offset < max_search_bytes:
                    max_extent = max(max_extent, val_offset + data_size)

                # Tag 0xC612 = DNGVersion
                if tag == 0xC612:
                    is_dng = True

                # Tag 0x010F = Make (camera manufacturer)
                if tag == 0x010F and count < 64:
                    if data_size <= 4:
                        detected_make = (
                            val_or_offset[:count].decode("ascii", errors="ignore").upper()
                        )
                    elif header_offset + val_offset < limit_offset:
                        try:
                            to_read = min(count, 32, limit_offset - (header_offset + val_offset))
                            make_bytes = device.read_at(header_offset + val_offset, to_read)
                            detected_make = make_bytes.decode("ascii", errors="ignore").upper()
                        except DeviceReadError:
                            pass

                # SubIFDs (0x014A)
                if tag == 0x014A:
                    sub_offsets = self._read_uint_array(
                        device,
                        header_offset,
                        endian,
                        field_type,
                        count,
                        val_or_offset,
                        limit_offset,
                        max_array_bytes,
                    )
                    for sub_off in sub_offsets:
                        if 8 <= sub_off < max_search_bytes and sub_off not in seen_ifds:
                            ifd_queue.append(sub_off)

                # StripOffsets (0x0111) or TileOffsets (0x0144)
                elif tag in (0x0111, 0x0144):
                    strip_offsets.extend(
                        self._read_uint_array(
                            device,
                            header_offset,
                            endian,
                            field_type,
                            count,
                            val_or_offset,
                            limit_offset,
                            max_array_bytes,
                        )
                    )

                # StripByteCounts (0x0117) or TileByteCounts (0x0145)
                elif tag in (0x0117, 0x0145):
                    strip_counts.extend(
                        self._read_uint_array(
                            device,
                            header_offset,
                            endian,
                            field_type,
                            count,
                            val_or_offset,
                            limit_offset,
                            max_array_bytes,
                        )
                    )

                # JPEGInterchangeFormat (0x0201) & JPEGInterchangeFormatLength (0x0202)
                elif tag == 0x0201:
                    vals = self._read_uint_array(
                        device,
                        header_offset,
                        endian,
                        field_type,
                        count,
                        val_or_offset,
                        limit_offset,
                        max_array_bytes,
                    )
                    if vals:
                        jpeg_interchange_off = vals[0]
                elif tag == 0x0202:
                    vals = self._read_uint_array(
                        device,
                        header_offset,
                        endian,
                        field_type,
                        count,
                        val_or_offset,
                        limit_offset,
                        max_array_bytes,
                    )
                    if vals:
                        jpeg_interchange_len = vals[0]

            for s_off, s_cnt in zip(strip_offsets, strip_counts, strict=False):
                if s_off + s_cnt <= max_search_bytes:
                    max_extent = max(max_extent, s_off + s_cnt)

            if (
                jpeg_interchange_off is not None
                and jpeg_interchange_len is not None
                and jpeg_interchange_off + jpeg_interchange_len <= max_search_bytes
            ):
                max_extent = max(max_extent, jpeg_interchange_off + jpeg_interchange_len)

            # Read next IFD offset
            try:
                next_ifd_bytes = device.read_at(ifd_abs + 2 + num_entries * 12, 4)
                if len(next_ifd_bytes) == 4:
                    next_ifd = struct.unpack(f"{endian}I", next_ifd_bytes)[0]
                    if 8 <= next_ifd < max_search_bytes and next_ifd not in seen_ifds:
                        ifd_queue.append(next_ifd)
            except DeviceReadError:
                pass

        # Classify extension
        extension = "tif"
        if is_cr2:
            extension = "cr2"
        elif is_dng:
            extension = "dng"
        elif "CANON" in detected_make:
            extension = "cr2"
        elif "NIKON" in detected_make:
            extension = "nef"
        elif "SONY" in detected_make:
            extension = "arw"
        elif self._target_format in ("CR2", "NEF", "ARW", "DNG"):
            extension = self.default_extension

        total_size = min(max_extent, max_search_bytes)

        if ifds_walked > 0 and header_offset + total_size <= device.size_bytes:
            return ValidationResult(
                status=CandidateStatus.STRUCTURE_VALIDATED,
                size_bytes=total_size,
                extension=extension,
                notes=f"Valid TIFF/RAW ({ifds_walked} IFDs, {extension.upper()}, {total_size} B)",
            )

        if ifds_walked > 0:
            return ValidationResult(
                status=CandidateStatus.TRUNCATED,
                size_bytes=min(total_size, device.size_bytes - header_offset),
                extension=extension,
                notes=f"Truncated TIFF/RAW file ({ifds_walked} IFDs parsed)",
            )

        return ValidationResult(
            status=CandidateStatus.SIGNATURE_MATCHED,
            size_bytes=max(max_extent, 8),
            extension=extension,
            notes="TIFF signature matched without verified IFD",
        )

    def _read_uint_array(
        self,
        device: ReadOnlyBlockDevice,
        header_offset: int,
        endian: str,
        field_type: int,
        count: int,
        val_or_offset: bytes,
        limit_offset: int,
        max_array_bytes: int,
    ) -> list[int]:
        """Read unsigned integer array (BYTE/SHORT/LONG/IFD) inline or out-of-line."""
        if count <= 0:
            return []
        if field_type == 3:
            elem_size = 2
            code = "H"
        elif field_type in (1, 6, 7):
            elem_size = 1
            code = "B"
        else:
            elem_size = 4
            code = "I"

        total_bytes = count * elem_size
        if total_bytes <= 4:
            return list(struct.unpack(f"{endian}{count}{code}", val_or_offset[:total_bytes]))

        val_offset = struct.unpack(f"{endian}I", val_or_offset)[0]
        abs_off = header_offset + val_offset
        if val_offset < 8 or abs_off >= limit_offset:
            return []

        to_read = min(total_bytes, max_array_bytes, limit_offset - abs_off)
        if to_read < elem_size:
            return []

        try:
            raw = device.read_at(abs_off, to_read)
        except DeviceReadError:
            return []

        n_items = len(raw) // elem_size
        if n_items <= 0:
            return []
        return list(struct.unpack(f"{endian}{n_items}{code}", raw[: n_items * elem_size]))
