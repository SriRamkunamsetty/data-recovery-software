"""Display labels and tones for factual candidate statuses matching docs/STATUSES.md."""

from __future__ import annotations

from recoverx.domain.enums import CandidateStatus

_VIEW: dict[CandidateStatus, tuple[str, str]] = {
    CandidateStatus.METADATA_RECOVERED: ("Metadata recovered", "ok"),
    CandidateStatus.SIGNATURE_MATCHED: ("Signature matched", "primary"),
    CandidateStatus.STRUCTURE_VALIDATED: ("Structure validated", "accent"),
    CandidateStatus.PREVIEW_VALIDATED: ("Preview validated", "ok"),
    CandidateStatus.PARTIALLY_READABLE: ("Partially readable", "warn"),
    CandidateStatus.TRUNCATED: ("Truncated", "warn"),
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
