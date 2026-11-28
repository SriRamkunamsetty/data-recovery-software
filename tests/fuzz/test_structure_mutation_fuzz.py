"""Structure-aware mutation fuzzing across partition tables, filesystems, and validators (M23)."""

from __future__ import annotations

import os
import random
import struct
import time
import tracemalloc
from pathlib import Path

from recoverx.carving.registry import SignatureRegistry
from recoverx.domain.device import DeviceIdentity, StorageDevice
from recoverx.domain.enums import DeviceTriageStatus
from recoverx.filesystems.exfat.parser import ExFatFileSystem
from recoverx.filesystems.exfat.vbr import ExFatVbr
from recoverx.filesystems.fat.bpb import FatBpb
from recoverx.filesystems.fat.parser import FatFileSystem
from recoverx.filesystems.ntfs.attributes import parse_data_runs
from recoverx.filesystems.ntfs.boot import NtfsBootSector
from recoverx.filesystems.ntfs.mft_record import MftRecord
from recoverx.filesystems.ntfs.parser import NtfsFileSystem
from recoverx.infrastructure.storage.base import (
    DeviceOutOfBoundsError,
    DeviceReadError,
    ReadOnlyBlockDevice,
)
from recoverx.partitions.analyzer import PartitionAnalyzer
from recoverx.partitions.gpt import GptParser
from recoverx.partitions.mbr import MbrParser

_CORPUS_DIR = Path(__file__).resolve().parent / "corpus"

_ALLOWED_EXCEPTIONS = (
    ValueError,
    EOFError,
    DeviceReadError,
    DeviceOutOfBoundsError,
)


class _BytesBlockDevice(ReadOnlyBlockDevice):
    """Fast in-memory ReadOnlyBlockDevice strictly for fuzz harnesses."""

    def __init__(self, data: bytes, sector_size: int = 512) -> None:
        self._data = data
        self._sector_size = sector_size
        self._closed = False
        ident = DeviceIdentity(
            vendor="Fuzz",
            product="MemorySeed",
            serial="0",
            capacity_bytes=len(data),
            logical_sector_size=sector_size,
            physical_sector_size=sector_size,
            disk_identifier="fuzz-mem",
            sector0_hash="",
        )
        self._info = StorageDevice(
            identity=ident,
            bus_type="Image",
            physical_disk_number=None,
            drive_letters=(),
            is_removable=None,
            is_read_only=True,
            triage_status=DeviceTriageStatus.UNKNOWN,
        )

    @property
    def identity(self) -> DeviceIdentity:
        return self._info.identity

    @property
    def device_info(self) -> StorageDevice:
        return self._info

    @property
    def size_bytes(self) -> int:
        return len(self._data)

    @property
    def logical_sector_size(self) -> int:
        return self._sector_size

    @property
    def is_closed(self) -> bool:
        return self._closed

    def read_at(self, offset: int, length: int) -> bytes:
        self.validate_bounds(offset, length)
        return self._data[offset : offset + length]

    def close(self) -> None:
        self._closed = True


def _mutate_bytes(rng: random.Random, seed: bytes) -> bytes:
    """Apply bit flips, extreme integer injections, truncation, or splice."""
    if not seed:
        if rng.random() < 0.1:
            return os.urandom(64)
        return bytes(rng.getrandbits(8) for _ in range(512))
    buf = bytearray(seed)
    mode = rng.choice(["flip", "u32_extreme", "u16_extreme", "truncate", "zero_span"])
    if mode == "flip":
        for _ in range(rng.randint(1, min(16, len(buf)))):
            pos = rng.randrange(len(buf))
            buf[pos] ^= 1 << rng.randrange(8)
    elif mode == "u32_extreme" and len(buf) >= 4:
        pos = rng.randrange(0, len(buf) - 3)
        val = rng.choice([0, 1, 0x7FFFFFFF, 0xFFFFFFFF, 0x0FFFFFFF])
        buf[pos : pos + 4] = struct.pack("<I", val)
    elif mode == "u16_extreme" and len(buf) >= 2:
        pos = rng.randrange(0, len(buf) - 1)
        val = rng.choice([0, 1, 0x7FFF, 0xFFFF])
        buf[pos : pos + 2] = struct.pack("<H", val)
    elif mode == "truncate" and len(buf) > 16:
        cut = rng.randint(8, len(buf) - 1)
        del buf[cut:]
    elif mode == "zero_span" and len(buf) > 8:
        start = rng.randrange(len(buf) - 4)
        end = min(len(buf), start + rng.randint(4, 64))
        buf[start:end] = b"\x00" * (end - start)
    return bytes(buf)


def _fuzz_iterations() -> int:
    try:
        return max(5, int(os.environ.get("RECOVERX_FUZZ_ITERS", "20")))
    except ValueError:
        return 20


def _fuzz_seed() -> int:
    try:
        return int(os.environ.get("RECOVERX_FUZZ_SEED", "20261128"))
    except ValueError:
        return 20261128


def _assert_bounded(fn: object, *args: object) -> None:
    """Execute parser/validator call asserting bounded latency, memory, and safe error handling."""
    t0 = time.perf_counter()
    try:
        fn(*args)  # type: ignore[operator]
    except _ALLOWED_EXCEPTIONS:
        pass
    except Exception as exc:
        # Domain filesystem exceptions are safe; raw Python crashes are failures
        if not exc.__class__.__module__.startswith("recoverx."):
            raise AssertionError(
                f"Unhandled non-domain exception {type(exc).__name__}: {exc}"
            ) from exc
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"Fuzz iteration took too long: {elapsed:.2f}s"


def test_corpus_directory_has_seeds() -> None:
    """M23: Committed fuzz seed corpus is non-empty and includes MP4 and 7z seeds."""
    bins = sorted(_CORPUS_DIR.glob("*.bin"))
    names = {p.name for p in bins}
    assert len(bins) >= 10, f"Expected >= 10 binary corpus seeds, found {len(bins)}"
    assert "sample_mp4.bin" in names
    assert "sample_7z.bin" in names


def test_structure_mutation_partitions_and_filesystems() -> None:
    """M23: Structure-aware fuzzing across MBR, GPT, FAT, exFAT, NTFS, and MFT records."""
    rng = random.Random(_fuzz_seed())
    iters = _fuzz_iterations()
    bins = {p.stem: p.read_bytes() for p in sorted(_CORPUS_DIR.glob("*.bin"))}

    tracemalloc.start()
    try:
        for _ in range(iters):
            for name, raw in bins.items():
                mut = _mutate_bytes(rng, raw)
                dev = _BytesBlockDevice(mut)
                if "mbr" in name or "gpt" in name:
                    _assert_bounded(MbrParser.parse, dev)
                    _assert_bounded(GptParser.parse, dev)
                    _assert_bounded(PartitionAnalyzer.analyze, dev, False)
                if "fat16" in name:
                    _assert_bounded(FatBpb.from_reader, dev)
                    _assert_bounded(FatFileSystem().recover_candidates, dev)
                if "exfat" in name:
                    _assert_bounded(ExFatVbr.from_reader, dev)
                    _assert_bounded(ExFatFileSystem().recover_candidates, dev)
                if "ntfs" in name:
                    _assert_bounded(NtfsBootSector.from_reader, dev)
                    _assert_bounded(NtfsFileSystem().recover_candidates, dev)
                    _assert_bounded(MftRecord.from_bytes, mut[:1024], 512, 0, 1024)
                    _assert_bounded(parse_data_runs, mut[:128], 1024, 64)

        _cur, peak = tracemalloc.get_traced_memory()
        assert peak < 64 * 1024 * 1024, f"Peak memory during fuzzing exceeded 64 MiB: {peak}"
    finally:
        tracemalloc.stop()


def test_structure_mutation_all_format_validators() -> None:
    """M23: Mutate format headers/trailers across all SignatureRegistry validators."""
    rng = random.Random(_fuzz_seed() + 1)
    iters = _fuzz_iterations()
    reg = SignatureRegistry.default_registry()
    bins = sorted(_CORPUS_DIR.glob("sample_*.bin"))
    corpus_blobs = [p.read_bytes() for p in bins]

    validators = [sig.validator for sig in reg.signatures]
    assert len(validators) >= 12

    tracemalloc.start()
    try:
        for _ in range(iters):
            for validator in validators:
                base = rng.choice(corpus_blobs) if corpus_blobs else b"\x00" * 128
                # Prefix matching magic so validator parser body is deeply exercised
                payload = _mutate_bytes(rng, validator.magic_bytes + base)
                dev = _BytesBlockDevice(payload, sector_size=512)
                _assert_bounded(validator.validate, dev, 0, max(len(payload), 4096))
            for seed_path in bins:
                seed_data = seed_path.read_bytes()
                mut_seed = _mutate_bytes(rng, seed_data)
                dev = _BytesBlockDevice(mut_seed, sector_size=512)
                ext = seed_path.stem.removeprefix("sample_")
                if ext == "jpeg":
                    ext = "jpg"
                matched = reg.get_validator_for_extension(ext)
                if matched is not None:
                    _assert_bounded(matched.validate, dev, 0, max(len(mut_seed), 4096))
        _cur, peak = tracemalloc.get_traced_memory()
        assert peak < 64 * 1024 * 1024, f"Validator fuzz peak memory exceeded 64 MiB: {peak}"
    finally:
        tracemalloc.stop()
