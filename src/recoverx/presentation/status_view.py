"""Display labels and tones for candidate statuses (domain values are never altered here)."""

from __future__ import annotations

from recoverx.domain.enums import CandidateStatus

# NOTE: the engine emits PREVIEW_VALIDATED after a *structure* walk, with no decoded preview.
# The UI therefore shows it as "Structure validated" so it never claims more than was verified.
_VIEW: dict[CandidateStatus, tuple[str, str]] = {
    CandidateStatus.METADATA_RECOVERED: ("Metadata recovered", "ok"),
    CandidateStatus.SIGNATURE_MATCHED: ("Signature matched", "primary"),
    CandidateStatus.PREVIEW_VALIDATED: ("Structure validated", "accent"),
    CandidateStatus.PARTIALLY_READABLE: ("Partially readable", "warn"),
    CandidateStatus.TRUNCATED: ("Truncated", "warn"),
    CandidateStatus.CORRUPTED: ("Damaged", "bad"),
    CandidateStatus.UNALLOCATED: ("Unallocated", "neutral"),
    CandidateStatus.ALLOCATED: ("Active file", "neutral"),
    CandidateStatus.OVERWRITTEN: ("Overwritten", "bad"),
    CandidateStatus.UNVERIFIED: ("Unverified", "neutral"),
    CandidateStatus.RECOVERY_FAILED: ("Recovery failed", "bad"),
}


def status_label(status: CandidateStatus) -> str:
    """Return the label to display for a status."""
    return _VIEW.get(status, (str(status.value), "neutral"))[0]


def status_tone(status: CandidateStatus) -> str:
    """Return the colour tone for a status."""
    return _VIEW.get(status, (str(status.value), "neutral"))[1]


ALL_LABELS = [v[0] for v in _VIEW.values()]

CATEGORIES: dict[str, tuple[str, set[str]]] = {
    "Images": (
        "image",
        {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".svg"},
    ),
    "Documents": (
        "file-text",
        {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".txt", ".csv", ".rtf"},
    ),
    "Videos": ("video", {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv"}),
    "Archives": ("archive", {".zip", ".rar", ".7z", ".tar", ".gz"}),
}


def category_of(ext: str) -> str:
    """Return the category name for a file extension."""
    e = ext.lower()
    if e and not e.startswith("."):
        e = "." + e
    for name, (_icon, exts) in CATEGORIES.items():
        if e in exts:
            return name
    return "Other"
