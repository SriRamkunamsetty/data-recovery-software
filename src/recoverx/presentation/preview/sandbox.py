"""Hardened out-of-process preview executor with Job Object / RLIMIT isolation (M20)."""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import Any

from recoverx.config import AppConfig
from recoverx.domain.candidate import RecoveryCandidate
from recoverx.domain.enums import CandidateStatus

logger = logging.getLogger(__name__)

_DEFAULT_APP_CONFIG = AppConfig()
MAX_PREVIEW_INPUT_BYTES = _DEFAULT_APP_CONFIG.max_preview_file_size_bytes
MAX_IMAGE_DIM = _DEFAULT_APP_CONFIG.max_preview_image_dimension
DEFAULT_PREVIEW_TIMEOUT_SECONDS = _DEFAULT_APP_CONFIG.preview_timeout_seconds
MAX_PREVIEW_OUTPUT_BYTES = 8 * 1024 * 1024  # 8 MiB stdout cap
DEFAULT_SANDBOX_MEMORY_BYTES = 256 * 1024 * 1024  # 256 MiB Job Object cap

_REAL_DECODED_PREVIEW_TYPES = frozenset(
    {"image", "text", "audio", "video", "sqlite", "archive", "pdf", "document"}
)


@dataclass(frozen=True)
class PreviewResult:
    """Outcome of sandboxed preview generation."""

    success: bool
    preview_type: str  # image, text, audio, video, sqlite, archive, pdf, document, metadata, error
    metadata: dict[str, Any] = field(default_factory=dict)
    content: str = ""
    image_b64: str = ""
    entries: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


def _build_stripped_env() -> dict[str, str]:
    """Construct a minimal subprocess environment without leaking user secrets."""
    allowed_keys = ("PATH", "PYTHONPATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "QT_QPA_PLATFORM")
    env = {k: os.environ[k] for k in allowed_keys if k in os.environ}
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    temp_root = env.get("TEMP") or env.get("TMP") or tempfile.gettempdir()
    env["HOME"] = temp_root
    env["USERPROFILE"] = temp_root
    env["LOCALAPPDATA"] = temp_root
    return env


def _spawn_in_windows_job(
    cmd: list[str],
    input_bytes: bytes,
    timeout_sec: float,
    memory_limit_bytes: int,
) -> tuple[int, bytes, bytes]:
    """Run subprocess inside a Win32 Job Object with memory, single-process, and UI caps."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _BasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimitInfo),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _BasicUiRestrictions(ctypes.Structure):
        _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]

    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    job = kernel32.CreateJobObjectW(None, None)
    if job:
        limit_flags = (
            0x00000008 | 0x00000100 | 0x00002000
        )  # ACTIVE_PROCESS | PROCESS_MEM | KILL_CLOSE
        ext = _ExtendedLimitInfo()
        ext.BasicLimitInformation.LimitFlags = limit_flags
        ext.BasicLimitInformation.ActiveProcessLimit = 1
        ext.ProcessMemoryLimit = memory_limit_bytes
        kernel32.SetInformationJobObject(job, 9, ctypes.byref(ext), ctypes.sizeof(ext))

        # Restrict clipboard, display settings, and global atoms (BasicUIRestrictions = class 4)
        ui_rest = _BasicUiRestrictions(
            UIRestrictionsClass=0x00000004 | 0x00000002 | 0x00000010 | 0x00000020
        )
        kernel32.SetInformationJobObject(job, 4, ctypes.byref(ui_rest), ctypes.sizeof(ui_rest))

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_build_stripped_env(),
        creationflags=creation_flags,
    )
    try:
        raw_handle = getattr(proc, "_handle", None)
        if job and raw_handle is not None:
            kernel32.AssignProcessToJobObject(job, wintypes.HANDLE(int(raw_handle)))
        out_b, err_b = proc.communicate(input=input_bytes, timeout=timeout_sec)
        return proc.returncode, out_b, err_b
    except subprocess.TimeoutExpired:
        if job:
            kernel32.TerminateJobObject(job, 1)
        proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=1.0)
        raise
    finally:
        if job:
            kernel32.CloseHandle(job)


class PreviewSandbox:
    """Executes untrusted file preview decoding inside an isolated, capped subprocess.

    CLAUDE.md Rules 4 & 12:
    - Recovered content is decoded ONLY inside the preview worker subprocess.
    - Host uses Win32 Job Object (memory, single-process, UI restrictions, kill-on-close)
      on Windows, stripped environment, and bounded output parsing.
    - Preview success alone authorizes CandidateStatus.PREVIEW_VALIDATED.
    """

    def __init__(
        self,
        default_timeout_sec: float | None = None,
        memory_limit_bytes: int = DEFAULT_SANDBOX_MEMORY_BYTES,
        max_input_bytes: int | None = None,
        max_image_dim: int | None = None,
    ) -> None:
        cfg = AppConfig()
        self.default_timeout = (
            default_timeout_sec if default_timeout_sec is not None else cfg.preview_timeout_seconds
        )
        self.memory_limit_bytes = memory_limit_bytes
        self.max_input_bytes = (
            max_input_bytes if max_input_bytes is not None else cfg.max_preview_file_size_bytes
        )
        self.max_image_dim = (
            max_image_dim if max_image_dim is not None else cfg.max_preview_image_dimension
        )

    def apply_outcome_to_candidate(
        self, candidate: RecoveryCandidate, result: PreviewResult
    ) -> RecoveryCandidate:
        """Promote candidate to PREVIEW_VALIDATED only on real decoded preview.

        Fallback binary hex-sample previews ('metadata') never falsify a decode:
        they preserve existing structural/metadata status without promoting.
        """
        if result.success and result.preview_type in _REAL_DECODED_PREVIEW_TYPES:
            new_status = CandidateStatus.PREVIEW_VALIDATED
            reason = ""
        elif result.success and result.preview_type == "metadata":
            new_status = (
                candidate.status
                if candidate.status != CandidateStatus.PREVIEW_VALIDATED
                else CandidateStatus.UNVERIFIED
            )
            reason = candidate.status_reason
        else:
            new_status = CandidateStatus.UNVERIFIED
            reason = result.error or "Preview decoding failed"

        return RecoveryCandidate(
            candidate_id=candidate.candidate_id,
            filename=candidate.filename,
            relative_path=candidate.relative_path,
            extension=candidate.extension,
            size_bytes=candidate.size_bytes,
            source_offset=candidate.source_offset,
            source_method=candidate.source_method,
            status=new_status,
            sha256_hash=candidate.sha256_hash,
            created_at=candidate.created_at,
            modified_at=candidate.modified_at,
            notes=candidate.notes,
            allocation_state=candidate.allocation_state,
            status_reason=reason,
            data_extents=candidate.data_extents,
            resident_mft_offset=candidate.resident_mft_offset,
            resident_sector_size=candidate.resident_sector_size,
        )

    def generate_preview(
        self,
        data: bytes,
        extension: str,
        timeout_sec: float | None = None,
        max_dim: int | None = None,
    ) -> PreviewResult:
        """Run worker in sandboxed subprocess with memory, UI, and time caps."""
        if not data:
            return PreviewResult(
                success=False,
                preview_type="error",
                error="Empty candidate payload (0 bytes).",
            )

        timeout = timeout_sec if timeout_sec is not None else self.default_timeout
        effective_max_dim = max_dim if max_dim is not None else self.max_image_dim
        ext_clean = extension.lower().lstrip(".")
        limited_data = data[: self.max_input_bytes]

        if getattr(sys, "frozen", False):
            cmd = [
                sys.executable,
                "preview-worker",
                f"--ext={ext_clean}",
                f"--max-dim={effective_max_dim}",
            ]
        else:
            cmd = [
                sys.executable,
                "-m",
                "recoverx.presentation.preview.worker",
                f"--ext={ext_clean}",
                f"--max-dim={effective_max_dim}",
            ]

        try:
            if os.name == "nt":
                returncode, stdout_b, stderr_b = _spawn_in_windows_job(
                    cmd, limited_data, timeout, self.memory_limit_bytes
                )
            else:

                def _posix_limits() -> None:
                    import importlib

                    res_mod: Any = importlib.import_module("resource")
                    with contextlib.suppress(Exception):
                        res_mod.setrlimit(
                            res_mod.RLIMIT_AS,
                            (self.memory_limit_bytes, self.memory_limit_bytes),
                        )

                proc = subprocess.run(
                    cmd,
                    input=limited_data,
                    capture_output=True,
                    timeout=timeout,
                    env=_build_stripped_env(),
                    preexec_fn=_posix_limits,
                    check=False,
                )
                returncode, stdout_b, stderr_b = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            logger.warning("Preview subprocess timed out after %.1fs on .%s", timeout, ext_clean)
            return PreviewResult(
                success=False,
                preview_type="error",
                error=f"Preview timed out ({timeout:.1f}s limit exceeded). Process killed safely.",
            )
        except Exception as exc:
            logger.exception("Failed to launch preview worker: %s", exc)
            return PreviewResult(
                success=False,
                preview_type="error",
                error=f"Could not spawn preview sandbox: {exc}",
            )

        if returncode != 0:
            err_msg = stderr_b.decode("utf-8", errors="replace").strip()
            return PreviewResult(
                success=False,
                preview_type="error",
                error=f"Preview subprocess failed (code {returncode}): {err_msg}",
            )

        if len(stdout_b) > MAX_PREVIEW_OUTPUT_BYTES:
            return PreviewResult(
                success=False,
                preview_type="error",
                error="Preview worker output exceeded maximum size cap.",
            )

        out_text = stdout_b.decode("utf-8", errors="replace").strip()
        if not out_text:
            return PreviewResult(
                success=False,
                preview_type="error",
                error="Preview worker returned empty output.",
            )

        try:
            data_dict = json.loads(out_text)
            return PreviewResult(
                success=bool(data_dict.get("success", False)),
                preview_type=str(data_dict.get("preview_type", "error")),
                metadata=dict(data_dict.get("metadata", {})),
                content=str(data_dict.get("content", "")),
                image_b64=str(data_dict.get("image_b64", "")),
                entries=list(data_dict.get("entries", [])),
                error=str(data_dict.get("error", "")),
            )
        except json.JSONDecodeError as exc:
            return PreviewResult(
                success=False,
                preview_type="error",
                error=f"Malformed response from preview worker: {exc}",
            )
