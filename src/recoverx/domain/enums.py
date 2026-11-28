"""Core domain enumerations for RecoverX."""

from enum import StrEnum


class CandidateStatus(StrEnum):
    """Factual candidate statuses matching docs/STATUSES.md (CLAUDE.md Rule 7).

    None of these values is a percentage recovery probability.
    `Preview validated` is only ever assigned after a real preview decode in PreviewSandbox.
    """

    METADATA_RECOVERED = "Metadata recovered"
    SIGNATURE_MATCHED = "Signature matched"
    STRUCTURE_VALIDATED = "Structure validated"
    PREVIEW_VALIDATED = "Preview validated"
    PARTIALLY_READABLE = "Partially readable"
    TRUNCATED = "Truncated"
    UNVERIFIED = "Unverified"
    RECOVERY_FAILED = "Recovery failed"


class AllocationState(StrEnum):
    """Filesystem allocation state tracked separately from CandidateStatus."""

    DELETED_CHAIN_ASSUMED = "Deleted and cluster chain assumed"
    OVERWRITTEN = "Overwritten"
    UNALLOCATED = "Unallocated"
    ALLOCATED = "Allocated (active file)"
    DAMAGED_METADATA = "Damaged metadata"
    UNKNOWN = "Unknown allocation"
    UNRECOVERABLE = "Unrecoverable"


class DeviceTriageStatus(StrEnum):
    """Device health classification from preliminary inspection."""

    NOT_DETECTED = "Not detected by Windows"
    CONTROLLER_FAILURE = (
        "Detected, no media / 0 bytes / implausible capacity (likely controller failure)"
    )
    READABLE_WITH_ERRORS = "Readable with I/O errors (imaging recommended)"
    DAMAGED_PARTITION_TABLE = "Readable, partition table damaged or missing"
    UNRECOGNIZED_FILESYSTEM = "Readable, filesystem unrecognized or damaged"
    SUPPORTED_FILESYSTEM = "Readable, supported filesystem present"
    ENCRYPTED_VOLUME = "Encrypted volume detected"
    UNKNOWN = "Unknown"


class RecoverySourceMethod(StrEnum):
    """Method by which a candidate file was located."""

    METADATA = "Metadata"
    CARVING = "Carving"
    CARVED = "Carving"
    BOTH = "Both"
    REASSEMBLED = "Reassembled"


class JobStatus(StrEnum):
    """Lifecycle status of a scan or imaging job."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class FileSystemType(StrEnum):
    """Supported and recognized filesystem types."""

    FAT12 = "FAT12"
    FAT16 = "FAT16"
    FAT32 = "FAT32"
    EXFAT = "exFAT"
    NTFS = "NTFS"
    EXT4 = "ext4"
    UNKNOWN = "Unknown"
