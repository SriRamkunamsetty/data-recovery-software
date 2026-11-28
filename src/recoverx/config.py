"""Configuration module for RecoverX."""

import os
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


def default_work_directory() -> Path:
    """Return platform-standard application data directory outside source volumes."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "RecoverX"
        return Path.home() / "AppData" / "Local" / "RecoverX"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data) / "recoverx"
    return Path.home() / ".local" / "share" / "recoverx"


class CollisionPolicy(StrEnum):
    """File collision policies for recovery destination."""

    RENAME = "rename"
    SKIP = "skip"
    OVERWRITE_NEVER = "never_overwrite"


@dataclass(frozen=True)
class AppConfig:
    """Immutable application settings with safe defaults."""

    # Scanning & Carving limits
    scan_chunk_size_bytes: int = 1024 * 1024  # 1 MiB chunk size
    scan_overlap_bytes: int = 64 * 1024  # 64 KiB chunk overlap
    max_scan_memory_bytes: int = 256 * 1024 * 1024  # 256 MiB memory ceiling

    # Preview limits (untrusted recovered files)
    max_preview_file_size_bytes: int = 10 * 1024 * 1024  # 10 MiB max preview file
    max_preview_image_dimension: int = 4096  # 4096 x 4096 max dimensions
    preview_timeout_seconds: float = 5.0  # Kill preview subprocess after 5 seconds

    # Imaging settings
    default_imaging_block_size_bytes: int = 64 * 1024  # 64 KiB
    max_retries_per_bad_sector: int = 1  # Conservative retry for failing flash
    retry_delay_seconds: float = 0.05

    # Resource caps for adversarial disk structures (M24)
    max_fat_chain_length: int = 1_048_576
    max_directory_entries: int = 250_000
    max_mft_records: int = 2_000_000
    max_data_runs_per_attr: int = 65_536
    max_gpt_partitions: int = 256
    max_zip_entries: int = 100_000
    max_declared_file_size_bytes: int = 16 * 1024 * 1024 * 1024  # 16 GiB cap per file

    # Destination policy
    collision_policy: CollisionPolicy = CollisionPolicy.RENAME

    # Base application directory (for sessions, logs)
    work_directory: Path = field(default_factory=default_work_directory)

    def __post_init__(self) -> None:
        if self.scan_chunk_size_bytes <= 0:
            raise ValueError("scan_chunk_size_bytes must be positive")
        if self.scan_overlap_bytes < 0:
            raise ValueError("scan_overlap_bytes must be non-negative")
        if self.scan_overlap_bytes >= self.scan_chunk_size_bytes:
            raise ValueError("scan_overlap_bytes must be smaller than scan_chunk_size_bytes")
        if self.max_preview_file_size_bytes <= 0:
            raise ValueError("max_preview_file_size_bytes must be positive")
        if self.preview_timeout_seconds <= 0:
            raise ValueError("preview_timeout_seconds must be positive")
