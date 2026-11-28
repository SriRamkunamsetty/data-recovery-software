"""MFT reader, cluster run translation, and record iteration."""

import contextlib
from collections.abc import Iterator

from recoverx.carving.scanner import CancellationToken
from recoverx.config import AppConfig
from recoverx.filesystems.ntfs.attributes import (
    AttributeListEntry,
    AttributeType,
    DataRun,
    NtfsNonResidentAttribute,
    parse_attribute_list,
)
from recoverx.filesystems.ntfs.boot import NtfsBootSector
from recoverx.filesystems.ntfs.mft_record import MftRecord
from recoverx.infrastructure.storage.base import (
    DeviceClosedError,
    DeviceOutOfBoundsError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)


class MftReader:
    """Reads MFT records from an NTFS volume by resolving $MFT data runs."""

    def __init__(
        self,
        reader: ReadOnlyBlockDevice,
        boot_sector: NtfsBootSector,
    ) -> None:
        self.reader = reader
        self.boot_sector = boot_sector
        self.record_size = boot_sector.mft_record_size
        self.cluster_size = boot_sector.cluster_size
        self.mft_data_runs: list[DataRun] = []
        self.total_records = 0
        self.has_valid_record_zero = False

        self._initialize_mft_runs()

    def _try_parse_record_zero(self, record_bytes: bytes) -> MftRecord | None:
        """Parse candidate Record 0 bytes and ensure it carries non-resident $DATA runs."""
        try:
            rec0 = MftRecord.from_bytes(
                record_bytes,
                sector_size=self.boot_sector.bytes_per_sector,
                record_number=0,
                max_clusters=self.boot_sector.total_clusters,
            )
            data_attr = rec0.data_attribute
            if isinstance(data_attr, NtfsNonResidentAttribute) and data_attr.data_runs:
                return rec0
        except Exception:
            return None
        return None

    def load_attribute_list(self, record: MftRecord) -> list[AttributeListEntry]:
        """Return parsed $ATTRIBUTE_LIST entries (supporting both resident and non-resident)."""
        if record.attribute_list:
            return list(record.attribute_list)
        for attr in record.attributes:
            if (
                attr.attr_type == AttributeType.ATTRIBUTE_LIST
                and isinstance(attr, NtfsNonResidentAttribute)
                and attr.data_runs
                and 0 < attr.real_size <= 1024 * 1024
            ):
                buf = bytearray()
                remaining = min(attr.initialized_size, attr.real_size)
                for run in attr.data_runs:
                    if remaining <= 0:
                        break
                    take = min(remaining, run.cluster_count * self.cluster_size)
                    if run.is_sparse:
                        buf.extend(b"\x00" * take)
                    else:
                        try:
                            buf.extend(
                                self.reader.read_at(
                                    self.boot_sector.lcn_to_byte_offset(run.lcn), take
                                )
                            )
                        except Exception:
                            break
                    remaining -= take
                if buf:
                    return parse_attribute_list(bytes(buf))
        return []

    def _initialize_mft_runs(self) -> None:
        """Read Record 0 ($MFT) to extract data runs for the entire Master File Table."""
        rec0: MftRecord | None = None

        # 1. Try primary $MFT Record 0
        mft_offset = self.boot_sector.mft_byte_offset
        primary_bytes: bytes | None = None
        with contextlib.suppress(DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
            primary_bytes = self.reader.read_at(mft_offset, self.record_size)
        if primary_bytes is not None:
            rec0 = self._try_parse_record_zero(primary_bytes)

        # 2. If primary $MFT failed I/O, USN/parse, or lacked non-resident $DATA, try $MFTMirr
        if rec0 is None:
            mirr_bytes: bytes | None = None
            with contextlib.suppress(DeviceReadError, DeviceOutOfBoundsError, DeviceClosedError):
                mirr_offset = self.boot_sector.mft_mirr_byte_offset
                mirr_bytes = self.reader.read_at(mirr_offset, self.record_size)
            if mirr_bytes is not None:
                rec0 = self._try_parse_record_zero(mirr_bytes)

        if rec0 is not None:
            data_attr = rec0.data_attribute
            if isinstance(data_attr, NtfsNonResidentAttribute) and data_attr.data_runs:
                self.mft_data_runs = list(data_attr.data_runs)

                # Resolve Record 0 extension records via $ATTRIBUTE_LIST if $MFT spans records
                attr_list = self.load_attribute_list(rec0)
                if attr_list:
                    seen_ext: set[int] = {0}
                    for entry in attr_list:
                        ext_idx = entry.mft_record_index
                        if ext_idx in seen_ext:
                            continue
                        seen_ext.add(ext_idx)
                        ext_rec = self.read_record(ext_idx)
                        if ext_rec is not None and ext_rec.base_record_index == 0:
                            rec0.merge_extension_record(ext_rec)
                    merged_attr = rec0.data_attribute
                    if isinstance(merged_attr, NtfsNonResidentAttribute) and merged_attr.data_runs:
                        data_attr = merged_attr
                        self.mft_data_runs = list(data_attr.data_runs)

                if data_attr.real_size > 0:
                    self.total_records = data_attr.real_size // self.record_size
                self.has_valid_record_zero = True

        # Fallback if Record 0 had no non-resident runs: assume contiguous run at MFT start
        if not self.mft_data_runs:
            fallback_clusters = max(1, 1024 * self.record_size // self.cluster_size)
            self.mft_data_runs = [
                DataRun(
                    cluster_count=fallback_clusters,
                    lcn=self.boot_sector.mft_start_lcn,
                    is_sparse=False,
                )
            ]
            self.total_records = 1024

    def record_to_byte_offset(self, record_index: int) -> int | None:
        """Translate an MFT record index to an absolute byte offset on the storage device."""
        target_byte = record_index * self.record_size
        curr_stream_byte = 0

        for run in self.mft_data_runs:
            run_bytes = run.cluster_count * self.cluster_size
            if curr_stream_byte <= target_byte < curr_stream_byte + run_bytes:
                if run.is_sparse:
                    return None
                offset_in_run = target_byte - curr_stream_byte
                cluster_in_run = offset_in_run // self.cluster_size
                byte_in_cluster = offset_in_run % self.cluster_size
                lcn = run.lcn + cluster_in_run
                return self.boot_sector.lcn_to_byte_offset(lcn) + byte_in_cluster
            curr_stream_byte += run_bytes

        return None

    def read_record(self, record_index: int) -> MftRecord | None:
        """Read and parse an individual MFT record by index."""
        offset = self.record_to_byte_offset(record_index)
        if offset is None:
            return None

        if offset + self.record_size > self.reader.size_bytes:
            return None

        try:
            raw_bytes = self.reader.read_at(offset, self.record_size)
            rec = MftRecord.from_bytes(
                raw_bytes,
                sector_size=self.boot_sector.bytes_per_sector,
                record_number=record_index,
                max_clusters=self.boot_sector.total_clusters,
            )
            rec.mft_byte_offset = offset
            return rec
        except Exception:
            return None

    def iter_records(
        self,
        max_records: int | None = None,
        cancellation_token: CancellationToken | None = None,
    ) -> Iterator[MftRecord]:
        """Iterate all valid MFT records across the volume."""
        count_limit = (
            self.total_records if max_records is None else min(self.total_records, max_records)
        )
        count_limit = max(1, min(count_limit, AppConfig().max_mft_records))

        for rec_idx in range(count_limit):
            if cancellation_token and cancellation_token.is_cancelled:
                break

            record = self.read_record(rec_idx)
            if record is not None:
                yield record

    def scan_signature_records(
        self,
        cancellation_token: CancellationToken | None = None,
        max_records: int = 200_000,
    ) -> Iterator[MftRecord]:
        """Fallback scan for 'FILE' MFT record signatures when MFT record 0 is damaged."""
        rec_size = max(512, self.record_size)
        chunk_bytes = 1024 * 1024
        start_off = self.boot_sector.base_offset
        end_off = self.reader.size_bytes
        yielded = 0
        seen_offsets: set[int] = set()
        fallback_id = -1

        curr = start_off
        while curr + rec_size <= end_off and yielded < max_records:
            if cancellation_token and cancellation_token.is_cancelled:
                return
            to_read = min(chunk_bytes, end_off - curr)
            try:
                buf = self.reader.read_at(curr, to_read)
            except Exception:
                curr += chunk_bytes
                continue

            pos = 0
            while pos + rec_size <= len(buf) and yielded < max_records:
                if buf[pos : pos + 4] == b"FILE":
                    abs_off = curr + pos
                    if abs_off not in seen_offsets:
                        try:
                            rec = MftRecord.from_bytes(
                                buf[pos : pos + rec_size],
                                sector_size=self.boot_sector.bytes_per_sector,
                                record_number=fallback_id,
                                max_clusters=self.boot_sector.total_clusters,
                            )
                            if rec.record_number == fallback_id:
                                fallback_id -= 1
                            rec.mft_byte_offset = abs_off
                            rec.is_scanned_fallback = True
                            seen_offsets.add(abs_off)
                            yielded += 1
                            yield rec
                        except Exception:
                            pass
                pos += 512

            curr += max(rec_size, to_read - rec_size)
