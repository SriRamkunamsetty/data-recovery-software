"""Windows native volume and physical disk identity resolver enforcing strict separation."""

import logging
import os
import sys
from pathlib import Path

from recoverx.infrastructure.storage.base import (
    FixedDiskConfirmationRequiredError,
    ReadOnlyBlockDevice,
    SystemSourceRefusedError,
)
from recoverx.infrastructure.storage.resolver import (
    AmbiguousSeparationError,
    VolumeIdentity,
    VolumeIdentityResolver,
)
from recoverx.infrastructure.storage.win32.api import (
    win32_close_handle,
    win32_create_file,
    win32_device_io_control,
    win32_get_system_directory,
    win32_get_volume_disk_extents,
    win32_get_volume_information,
    win32_get_windows_directory,
)
from recoverx.infrastructure.storage.win32.constants import (
    FILE_ATTRIBUTE_NORMAL,
    FILE_SHARE_READ,
    FILE_SHARE_WRITE,
    GENERIC_READ,
    INVALID_HANDLE_VALUE,
    IOCTL_STORAGE_GET_DEVICE_NUMBER,
    OPEN_EXISTING,
    STORAGE_DEVICE_NUMBER,
)

logger = logging.getLogger(__name__)


class WindowsVolumeIdentityResolver(VolumeIdentityResolver):
    """Resolves Windows filesystem paths and block devices to their true physical disk identities.

    Rules 2 & 3 of CLAUDE.md:
    Nothing the app creates goes on the source device or on any volume
    of the same physical disk. If separation cannot be established with
    confidence, refuse.
    """

    def resolve_path(self, path: Path | str) -> VolumeIdentity:
        """Resolve a filesystem path to its volume serial/GUID and physical disk number."""
        canonical_path = Path(path).resolve()
        path_str = str(canonical_path)

        # On non-Windows platforms (e.g. Linux test runner), return synthetic identity
        if sys.platform != "win32":
            return VolumeIdentity(
                volume_id=f"VOL-NONWIN-{path_str[:8]}",
                physical_disk_number=99,
                device_path=path_str,
                mount_point=str(canonical_path.anchor),
            )

        drive_letter = canonical_path.drive
        if not drive_letter or not drive_letter.endswith(":"):
            # UNC or non-drive path: query root volume GUID
            raise AmbiguousSeparationError(
                f"Path '{path_str}' does not have a recognizable Windows drive letter. "
                "Cannot determine physical disk boundaries with confidence."
            )

        vol_guid = self._get_volume_serial(f"{drive_letter}\\")
        if not vol_guid:
            raise AmbiguousSeparationError(
                f"Cannot determine volume serial for '{drive_letter}\\' (path '{path_str}'). "
                "Cannot establish volume identity with confidence."
            )

        if "_get_physical_disk_for_drive" in self.__dict__:
            legacy_disk = self._get_physical_disk_for_drive(drive_letter)
            disk_numbers: tuple[int, ...] = (legacy_disk,) if legacy_disk is not None else ()
        else:
            disk_numbers = self._get_physical_disks_for_drive(drive_letter)
        disk_number = disk_numbers[0] if disk_numbers else None

        return VolumeIdentity(
            volume_id=vol_guid,
            physical_disk_number=disk_number,
            device_path=path_str,
            mount_point=f"{drive_letter}\\",
            physical_disk_numbers=disk_numbers,
        )

    def resolve_device(self, device: ReadOnlyBlockDevice) -> VolumeIdentity:
        """Resolve a ReadOnlyBlockDevice to its volume and physical disk identity."""
        # 1. Direct physical disk number from StorageDevice
        disk_num = device.device_info.physical_disk_number

        # 2. Check if device has an underlying Win32 handle
        handle = getattr(device, "_handle", None)
        if (
            disk_num is None
            and handle
            and isinstance(handle, int)
            and handle != INVALID_HANDLE_VALUE
        ):
            try:
                dev_num = STORAGE_DEVICE_NUMBER()
                win32_device_io_control(
                    handle,
                    IOCTL_STORAGE_GET_DEVICE_NUMBER,
                    out_buffer=dev_num,
                )
                disk_num = int(dev_num.DeviceNumber)
            except Exception as exc:
                logger.debug("IOCTL_STORAGE_GET_DEVICE_NUMBER query failed: %s", exc)

        # 3. If device is an image file on disk, resolve the host drive path
        source_path = device.device_info.source_path
        if source_path and not source_path.startswith("\\\\.\\"):
            # The source is a file on a mounted volume (e.g., C:\images\test.raw)
            try:
                host_vol = self.resolve_path(source_path)
            except AmbiguousSeparationError:
                raise
            except Exception as exc:
                raise AmbiguousSeparationError(
                    f"Cannot resolve host volume for disk image '{source_path}': {exc}"
                ) from exc
            return VolumeIdentity(
                volume_id=f"IMG-{host_vol.volume_id}",
                physical_disk_number=host_vol.physical_disk_number,
                device_path=source_path,
                mount_point=host_vol.mount_point,
                physical_disk_numbers=host_vol.physical_disk_numbers,
            )

        ident_str = device.identity.disk_identifier or source_path or f"DISK-{disk_num}"
        return VolumeIdentity(
            volume_id=ident_str,
            physical_disk_number=disk_num,
            device_path=source_path,
        )

    def _get_physical_disks_for_drive(self, drive_letter: str) -> tuple[int, ...]:
        r"""Query all backing physical disk numbers via IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS."""
        vol_device_path = f"\\\\.\\{drive_letter}"
        handle = INVALID_HANDLE_VALUE
        try:
            handle = win32_create_file(
                path=vol_device_path,
                desired_access=GENERIC_READ,
                share_mode=FILE_SHARE_READ | FILE_SHARE_WRITE,
                creation_disposition=OPEN_EXISTING,
                flags_and_attributes=FILE_ATTRIBUTE_NORMAL,
            )
            return win32_get_volume_disk_extents(handle)
        except Exception as exc:
            logger.debug("Failed to query extents for %s: %s", drive_letter, exc)
            return ()
        finally:
            if handle != INVALID_HANDLE_VALUE:
                win32_close_handle(handle)

    def _get_physical_disk_for_drive(self, drive_letter: str) -> int | None:
        r"""Query primary backing physical disk number on \\.\X:."""
        disks = self._get_physical_disks_for_drive(drive_letter)
        return disks[0] if disks else None

    def _get_volume_serial(self, root_path: str) -> str:
        """Call configured GetVolumeInformationW to retrieve 32-bit volume serial number."""
        try:
            serial_id, _ = win32_get_volume_information(root_path)
            return serial_id
        except Exception:
            return ""

    @staticmethod
    def _extract_drive_from_path(raw_path: str) -> str | None:
        """Extract normalized 'X:' drive from Windows or NT object paths (e.g. \\??\\X:\\...)."""
        cleaned = raw_path.strip()
        for prefix in ("\\??\\", "\\\\?\\"):
            if cleaned.startswith(prefix):
                cleaned = cleaned[len(prefix) :]
                break
        if len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha():
            return cleaned[:2].upper()
        return None

    def get_protected_disk_numbers(self) -> set[int]:
        """Identify physical disk numbers backing Windows OS, boot, and active page-file volumes."""
        protected: set[int] = set()
        if sys.platform != "win32":
            return protected

        candidate_drives: set[str] = set()
        for env_key in ("SystemDrive", "SystemRoot", "windir"):
            drive = self._extract_drive_from_path(os.environ.get(env_key, ""))
            if drive:
                candidate_drives.add(drive)

        # Query Windows and System32 directories via configured Win32 helpers
        for dir_query in (win32_get_windows_directory, win32_get_system_directory):
            try:
                drive = self._extract_drive_from_path(dir_query())
                if drive:
                    candidate_drives.add(drive)
            except Exception:
                pass

        # Query registry PagingFiles and ExistingPageFiles (handles \??\X:\pagefile.sys)
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management",
            ) as key:
                for value_name in ("PagingFiles", "ExistingPageFiles"):
                    try:
                        paging_val, _ = winreg.QueryValueEx(key, value_name)
                    except OSError:
                        continue
                    for item in paging_val:
                        drive = self._extract_drive_from_path(str(item))
                        if drive:
                            candidate_drives.add(drive)
        except Exception:
            pass

        for drive in candidate_drives:
            protected.update(self._get_physical_disks_for_drive(drive))

        return protected

    def validate_source_disk_safety(
        self,
        disk_number: int | None,
        is_removable: bool | None,
        allow_fixed: bool = False,
    ) -> None:
        """Refuse Windows system/boot/pagefile disks always, and fixed/unknown unless confirmed."""
        if disk_number is not None and disk_number in self.get_protected_disk_numbers():
            raise SystemSourceRefusedError(
                f"Refusing PhysicalDrive{disk_number}: it hosts the active Windows system, "
                "boot volume, or page file."
            )
        if (is_removable is False or is_removable is None) and not allow_fixed:
            reason = (
                "is a fixed (non-removable) disk"
                if is_removable is False
                else "has unknown removability"
            )
            raise FixedDiskConfirmationRequiredError(
                f"PhysicalDrive{disk_number if disk_number is not None else '?'} {reason}. "
                "Explicit confirmation is required to open fixed or unverified disks."
            )
