"""MFT record parsing, attribute extraction, and deleted file detection."""

import struct
from dataclasses import dataclass, field

from recoverx.filesystems.ntfs.attributes import (
    AttributeListEntry,
    AttributeType,
    DataRun,
    NtfsAttributeHeader,
    NtfsFileNameAttribute,
    NtfsNonResidentAttribute,
    NtfsResidentAttribute,
    NtfsStandardInformation,
    parse_attribute,
    parse_attribute_list,
)
from recoverx.filesystems.ntfs.fixup import apply_fixups


@dataclass
class MftRecord:
    """Parsed MFT file record containing header metadata and attributes."""

    record_number: int
    sequence_number: int
    hard_link_count: int
    is_in_use: bool
    is_directory: bool
    base_record_ref: int
    attributes: list[NtfsAttributeHeader] = field(default_factory=list)
    file_names: list[NtfsFileNameAttribute] = field(default_factory=list)
    mft_byte_offset: int | None = None
    is_scanned_fallback: bool = False
    standard_info: NtfsStandardInformation | None = None
    attribute_list: list[AttributeListEntry] = field(default_factory=list)
    data_record_mft_offset: int | None = None
    data_compression_unit: int = 0

    @property
    def base_record_index(self) -> int:
        """Lower 48 bits of base_record_ref (MFT index of base record, 0 if self is base)."""
        return self.base_record_ref & 0x0000FFFFFFFFFFFF

    @property
    def base_record_sequence(self) -> int:
        """Upper 16 bits of base_record_ref."""
        return (self.base_record_ref >> 48) & 0xFFFF

    @property
    def compression_unit_shift(self) -> int:
        """Return log2 compression unit cluster count for primary non-resident $DATA, or 0."""
        attr = self.data_attribute
        if isinstance(attr, NtfsNonResidentAttribute):
            attr_cu = getattr(attr, "compression_unit", 0)
            if isinstance(attr_cu, int) and attr_cu > 0:
                return attr_cu
        return self.data_compression_unit

    @property
    def is_encrypted(self) -> bool:
        """True if the file uses NTFS EFS encryption."""
        if self.standard_info is not None and (self.standard_info.flags & 0x4000):
            return True
        for attr in self.attributes:
            if attr.attr_type == AttributeType.DATA and attr.name == "" and (attr.flags & 0x4000):
                return True
            if attr.attr_type == AttributeType.LOGGED_UTILITY_STREAM and attr.name == "$EFS":
                return True
        return any(bool(fn.flags & 0x4000) for fn in self.file_names)

    @property
    def is_compressed(self) -> bool:
        """True if the file uses NTFS LZNT1 compression (and is not EFS-encrypted)."""
        if self.is_encrypted:
            return False
        if self.data_compression_unit > 0:
            return True
        if self.standard_info is not None and (self.standard_info.flags & 0x0800):
            return True
        for attr in self.attributes:
            if attr.attr_type == AttributeType.DATA and attr.name == "":
                if attr.flags & 0x0001:
                    return True
                attr_cu = getattr(attr, "compression_unit", 0)
                if isinstance(attr_cu, int) and attr_cu > 0:
                    return True
        return any(bool(fn.flags & 0x0800) for fn in self.file_names)

    @property
    def is_compressed_or_encrypted(self) -> bool:
        """True if the file uses NTFS LZNT1 compression or EFS encryption."""
        return self.is_encrypted or self.is_compressed

    @property
    def is_deleted(self) -> bool:
        """True if this MFT record represents a deleted or unallocated file/directory."""
        return not self.is_in_use

    @property
    def is_base_record(self) -> bool:
        """True if this is a primary base record (not an extension record)."""
        return self.base_record_ref == 0

    @property
    def best_file_name(self) -> NtfsFileNameAttribute | None:
        """Select preferred filename, prioritizing Win32/POSIX over 8.3 short names.

        NTFS records can have multiple $FILE_NAME attributes (e.g. Win32 long name and
        DOS short name). Namespaces:
        - 1: Win32
        - 3: Win32 & DOS
        - 0: POSIX
        - 2: DOS
        """
        if not self.file_names:
            return None

        # 1. Prefer Win32 / combined Win32+DOS names
        for fn in self.file_names:
            if fn.namespace in (1, 3):
                return fn

        # 2. Prefer POSIX
        for fn in self.file_names:
            if fn.namespace == 0:
                return fn

        # 3. Fallback to DOS 8.3 or whatever is available
        return self.file_names[0]

    @property
    def data_attribute(self) -> NtfsAttributeHeader | None:
        """Find the unnamed primary $DATA attribute stream (coalescing split extents)."""
        unnamed = [
            attr
            for attr in self.attributes
            if attr.attr_type == AttributeType.DATA and attr.name == ""
        ]
        if not unnamed:
            return None
        if len(unnamed) == 1:
            return unnamed[0]

        non_res = [a for a in unnamed if isinstance(a, NtfsNonResidentAttribute)]
        if not non_res:
            return unnamed[0]
        if len(non_res) == 1:
            return non_res[0]

        non_res.sort(key=lambda a: a.start_vcn)
        first = non_res[0]
        merged_runs: list[DataRun] = []
        for ext in non_res:
            merged_runs.extend(ext.data_runs)

        return NtfsNonResidentAttribute(
            attr_type=first.attr_type,
            length=first.length,
            is_non_resident=True,
            name=first.name,
            flags=first.flags,
            attr_id=first.attr_id,
            start_vcn=first.start_vcn,
            end_vcn=non_res[-1].end_vcn,
            allocated_size=first.allocated_size,
            real_size=first.real_size,
            initialized_size=first.initialized_size,
            data_runs=merged_runs,
        )

    @property
    def data_size(self) -> int:
        """Logical size of the primary unnamed data stream in bytes."""
        attr = self.data_attribute
        if attr is None:
            return 0
        if isinstance(attr, NtfsResidentAttribute):
            return attr.value_length
        if isinstance(attr, NtfsNonResidentAttribute):
            return attr.real_size
        return 0

    def merge_extension_record(self, ext: "MftRecord") -> None:
        """Merge attributes and metadata from an extension MFT record into this base record."""
        existing_keys = {
            (
                a.attr_type,
                a.name,
                a.attr_id,
                a.start_vcn if isinstance(a, NtfsNonResidentAttribute) else 0,
            )
            for a in self.attributes
        }
        for attr in ext.attributes:
            key = (
                attr.attr_type,
                attr.name,
                attr.attr_id,
                attr.start_vcn if isinstance(attr, NtfsNonResidentAttribute) else 0,
            )
            if key not in existing_keys:
                existing_keys.add(key)
                self.attributes.append(attr)
                if (
                    attr.attr_type == AttributeType.DATA
                    and attr.name == ""
                    and isinstance(attr, NtfsResidentAttribute)
                    and ext.mft_byte_offset is not None
                ):
                    self.data_record_mft_offset = ext.mft_byte_offset

        if self.standard_info is None and ext.standard_info is not None:
            self.standard_info = ext.standard_info

        if self.data_compression_unit == 0 and ext.data_compression_unit > 0:
            self.data_compression_unit = ext.data_compression_unit

        existing_names = {(fn.name, fn.namespace, fn.parent_record_index) for fn in self.file_names}
        for fn in ext.file_names:
            fn_key = (fn.name, fn.namespace, fn.parent_record_index)
            if fn_key not in existing_names:
                existing_names.add(fn_key)
                self.file_names.append(fn)

    @classmethod
    def from_bytes(
        cls,
        raw_bytes: bytes,
        sector_size: int = 512,
        record_number: int = -1,
        max_clusters: int = 1 << 48,
    ) -> "MftRecord":
        """Parse an MFT record from raw bytes after applying update sequence fixups.

        Args:
            raw_bytes: Raw record bytes from disk (typically 1024 bytes).
            sector_size: Underlying physical sector size for fixup validation.
            record_number: Caller-provided record index or negative fallback ID.
            max_clusters: Safety limit for data-run cluster validation.

        Returns:
            Parsed MftRecord with attributes and filenames.

        Raises:
            NtfsFixupError: If record fixup USN validation fails.
            CorruptedDirectoryError: If header offsets or attributes are malformed.
        """
        fixed = apply_fixups(raw_bytes, sector_size=sector_size)

        seq_num = struct.unpack_from("<H", fixed, 16)[0]
        link_count = struct.unpack_from("<H", fixed, 18)[0]
        first_attr_offset = struct.unpack_from("<H", fixed, 20)[0]
        flags = struct.unpack_from("<H", fixed, 22)[0]
        base_ref = struct.unpack_from("<Q", fixed, 32)[0]

        # Extract record number from header (NTFS 3.1+ offset 44) if caller passed < 0
        rec_num = record_number
        if rec_num < 0 and len(fixed) >= 48:
            header_rec_num = struct.unpack_from("<I", fixed, 44)[0]
            if header_rec_num > 0:
                rec_num = header_rec_num

        is_in_use = bool(flags & 0x0001)
        is_directory = bool(flags & 0x0002)

        attributes: list[NtfsAttributeHeader] = []
        file_names: list[NtfsFileNameAttribute] = []
        standard_info: NtfsStandardInformation | None = None
        attribute_list: list[AttributeListEntry] = []
        data_compression_unit = 0

        curr_off = first_attr_offset
        limit_off = len(fixed)

        while curr_off < limit_off:
            attr, attr_len = parse_attribute(fixed, curr_off, max_clusters=max_clusters)
            if attr is None or attr_len <= 0:
                break

            attributes.append(attr)

            if isinstance(attr, NtfsResidentAttribute):
                if attr.attr_type == AttributeType.STANDARD_INFORMATION and standard_info is None:
                    standard_info = NtfsStandardInformation.from_bytes(attr.data)
                elif attr.attr_type == AttributeType.ATTRIBUTE_LIST:
                    attribute_list.extend(parse_attribute_list(attr.data))
                elif attr.attr_type == AttributeType.FILE_NAME:
                    fn = NtfsFileNameAttribute.from_bytes(attr.data)
                    if fn is not None:
                        file_names.append(fn)
            elif (
                isinstance(attr, NtfsNonResidentAttribute)
                and attr.attr_type == AttributeType.DATA
                and attr.name == ""
                and data_compression_unit == 0
                and curr_off + 36 <= limit_off
            ):
                cu_shift = struct.unpack_from("<H", fixed, curr_off + 34)[0]
                if cu_shift > 0:
                    data_compression_unit = cu_shift

            curr_off += attr_len

        return cls(
            record_number=rec_num,
            sequence_number=seq_num,
            hard_link_count=link_count,
            is_in_use=is_in_use,
            is_directory=is_directory,
            base_record_ref=base_ref,
            attributes=attributes,
            file_names=file_names,
            standard_info=standard_info,
            attribute_list=attribute_list,
            data_compression_unit=data_compression_unit,
        )
