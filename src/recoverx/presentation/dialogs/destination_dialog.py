"""Recovery destination selection dialog enforcing strict source/destination separation."""

import logging
import shutil
from pathlib import Path
from typing import Any

from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLineEdit,
    QRadioButton,
    QVBoxLayout,
)

from recoverx.config import CollisionPolicy
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice
from recoverx.infrastructure.storage.resolver import (
    DestinationOnSourceError,
    VolumeIdentityResolver,
)
from recoverx.presentation.device_view import format_size
from recoverx.presentation.widgets.core import Banner, Button, IconBadge, make_label
from recoverx.services.destination_validator import get_destination_fs_info

logger = logging.getLogger(__name__)


class RecoveryDestinationDialog(QDialog):
    """Recovery wizard dialog with destination separation verification.

    Rules 2 & 3 of CLAUDE.md:
    Nothing the app creates goes on the source device or on any volume of the same physical disk.
    If separation cannot be verified with confidence, refuse.
    """

    def __init__(
        self,
        source_device: ReadOnlyBlockDevice,
        resolver: VolumeIdentityResolver,
        total_files: int,
        total_bytes: int,
        parent: Any = None,
        max_single_file_bytes: int | None = None,
    ) -> None:
        super().__init__(parent)
        self.source_device = source_device
        self.resolver = resolver
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.max_single_file_bytes = (
            max_single_file_bytes
            if max_single_file_bytes is not None
            else (total_bytes if total_files <= 1 else 0)
        )
        self.selected_destination: Path | None = None
        self.selected_policy = CollisionPolicy.RENAME

        self.setWindowTitle("Select Recovery Destination")
        self.setAccessibleName("Recovery Destination Dialog")
        self.setAccessibleDescription(
            "Dialog to select and verify a safe destination directory on a separate storage medium"
        )
        self.resize(600, 640)
        self.setMinimumWidth(520)

        self._setup_ui()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 26, 28, 22)
        layout.setSpacing(16)

        head = QHBoxLayout()
        head.setSpacing(14)
        head.addWidget(IconBadge("download", "primary", 44))
        col = QVBoxLayout()
        col.setSpacing(2)
        col.addWidget(make_label("Choose a recovery destination", "h2"))
        self.summary_label = make_label(
            f"Ready to recover {self.total_files:,} file(s), "
            f"{format_size(self.total_bytes)} in total.",
            "body",
            wrap=True,
        )
        self.summary_label.setAccessibleName("Recovery file count summary")
        col.addWidget(self.summary_label)
        head.addLayout(col, 1)
        layout.addLayout(head)

        safety = Banner("primary", "shield")
        safety.set_content(
            "The destination must be on a different physical disk",
            "Saving recovered files onto the source could overwrite the data you are "
            "trying to recover. "
            "RecoverX refuses any destination it cannot prove is separate.",
            "primary",
            "shield",
        )
        safety.setAccessibleName("Destination separation safety notice")
        layout.addWidget(safety)

        layout.addWidget(make_label("Destination folder", "h3"))
        path_layout = QHBoxLayout()
        path_layout.setSpacing(10)
        self.path_edit = QLineEdit()
        self.path_edit.setAccessibleName("Destination directory path input")
        self.path_edit.setPlaceholderText("Select a folder on a separate drive…")
        self.path_edit.textChanged.connect(self._validate_destination)
        path_layout.addWidget(self.path_edit, 1)
        self.browse_btn = Button("Browse…", "secondary", "folder-open")
        self.browse_btn.setAccessibleName("Browse destination directory button")
        self.browse_btn.clicked.connect(self._browse_directory)
        path_layout.addWidget(self.browse_btn)
        layout.addLayout(path_layout)

        self.status_banner = Banner("accent", "info")
        self.status_label = self.status_banner.message_lbl
        self.status_banner.set_content(
            "Destination check", "Please choose a destination directory.", "accent", "info"
        )
        self.status_label.setAccessibleName("Destination verification status message")
        layout.addWidget(self.status_banner)

        layout.addWidget(make_label("If a file name already exists", "h3"))
        self.rename_radio = QRadioButton(
            "Rename the new file automatically: (1), (2)…  (recommended)"
        )
        self.rename_radio.setAccessibleName("Rename collision policy radio button")
        self.rename_radio.setChecked(True)
        self.skip_radio = QRadioButton("Skip the existing file without overwriting")
        self.skip_radio.setAccessibleName("Skip collision policy radio button")
        self.fail_radio = QRadioButton("Stop immediately if any name collides")
        self.fail_radio.setAccessibleName("Fail collision policy radio button")
        for r in (self.rename_radio, self.skip_radio, self.fail_radio):
            layout.addWidget(r)
        layout.addWidget(make_label("Existing files are never overwritten.", "caption"))

        layout.addStretch(1)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch(1)
        self.cancel_btn = Button("Cancel", "secondary")
        self.cancel_btn.setAccessibleName("Cancel recovery button")
        self.cancel_btn.clicked.connect(self.reject)
        self.ok_btn = Button("Start recovery", "primary", "play")
        self.ok_btn.setAccessibleName("Confirm start recovery button")
        self.ok_btn.setEnabled(False)
        self.ok_btn.clicked.connect(self._on_confirm)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.ok_btn)
        layout.addLayout(buttons)

    def _set_status(self, title: str, text: str, tone: str, icon: str) -> None:
        self.status_banner.set_content(title, text, tone, icon)

    def _browse_directory(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select Recovery Destination Directory")
        if chosen:
            self.path_edit.setText(chosen)

    def _validate_destination(self) -> None:
        raw_path = self.path_edit.text().strip()

        if not raw_path:
            self._set_status(
                "Destination check", "Please choose a destination directory.", "accent", "info"
            )
            self.ok_btn.setEnabled(False)
            return

        dest_path = Path(raw_path)
        try:
            # Enforce separation via VolumeIdentityResolver (Rule 2 & 3 of CLAUDE.md)
            self.resolver.verify_separation(
                self.source_device,
                dest_path,
                role="destination directory",
            )

            free_bytes = 0
            probe_dir = dest_path if dest_path.exists() else dest_path.parent
            if probe_dir.exists():
                free_bytes = shutil.disk_usage(str(probe_dir)).free

            fs_name, max_fs_file = get_destination_fs_info(probe_dir)
            if max_fs_file is not None and self.max_single_file_bytes > max_fs_file:
                self._set_status(
                    "Filesystem file size limit",
                    f"Refused: Destination filesystem ({fs_name}) limits single files to "
                    f"{format_size(max_fs_file)}, smaller than "
                    f"{format_size(self.max_single_file_bytes)}.",
                    "bad",
                    "x",
                )
                self.ok_btn.setEnabled(False)
                return

            if free_bytes > 0 and free_bytes < self.total_bytes:
                self._set_status(
                    "Not enough free space",
                    f"Warning: Destination has only {format_size(free_bytes)} free; "
                    f"recovery requires {format_size(self.total_bytes)}.",
                    "warn",
                    "alert",
                )
            else:
                self._set_status(
                    "Separate disk confirmed",
                    "Verified: Destination resides on a confirmed separate volume.",
                    "ok",
                    "check",
                )
            self.ok_btn.setEnabled(True)

        except DestinationOnSourceError as exc:
            self._set_status(
                "Destination refused",
                f"Refused: Destination is on the same volume or physical disk as source! ({exc})",
                "bad",
                "x",
            )
            self.ok_btn.setEnabled(False)
        except Exception as exc:
            self._set_status(
                "Could not verify separation", f"Separation check error: {exc}", "bad", "alert"
            )
            self.ok_btn.setEnabled(False)

    def _on_confirm(self) -> None:
        self.selected_destination = Path(self.path_edit.text().strip())
        if self.skip_radio.isChecked():
            self.selected_policy = CollisionPolicy.SKIP
        elif self.fail_radio.isChecked():
            self.selected_policy = CollisionPolicy.OVERWRITE_NEVER
        else:
            self.selected_policy = CollisionPolicy.RENAME
        self.accept()
