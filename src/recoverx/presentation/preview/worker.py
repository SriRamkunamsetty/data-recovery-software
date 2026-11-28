"""Isolated subprocess worker for untrusted file previews."""

import base64
import contextlib
import io
import json
import re
import sqlite3
import struct
import sys
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QImageReader

from recoverx.config import AppConfig

_APP_CONFIG = AppConfig()
MAX_PREVIEW_INPUT_BYTES = _APP_CONFIG.max_preview_file_size_bytes
MAX_IMAGE_DIM = _APP_CONFIG.max_preview_image_dimension
MAX_DECODE_DIM = 16384  # Hard reject headers declaring absurd dimensions
MAX_DECODE_PIXELS = 32_000_000  # ~128 MiB RGBA uncompressed ceiling
MAX_DECODE_ALLOC_MIB = 64  # QImageReader allocation cap

_MAX_XML_UNCOMPRESSED_BYTES = 2 * 1024 * 1024  # 2 MiB per XML member
_MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 20 * 1024 * 1024  # 20 MiB cumulative ceiling
_MAX_DOCUMENT_TEXT_CHARS = 32 * 1024  # 32 KiB extracted document text cap
_MAX_SQLITE_TABLES = 50
_MAX_SQLITE_SAMPLE_ROWS = 5
_MAX_SQLITE_CELL_CHARS = 120


def _probe_tiff_dimensions(tiff_data: bytes) -> tuple[int, int] | None:
    """Safely extract IFD0 ImageWidth/ImageLength from a TIFF container."""
    if len(tiff_data) < 8:
        return None
    if tiff_data[:4] == b"II*\x00":
        endian = "<"
    elif tiff_data[:4] == b"MM\x00*":
        endian = ">"
    else:
        return None

    ifd0_offset = struct.unpack_from(f"{endian}I", tiff_data, 4)[0]
    if ifd0_offset + 2 > len(tiff_data):
        return None

    entry_count = min(struct.unpack_from(f"{endian}H", tiff_data, ifd0_offset)[0], 128)
    width = 0
    height = 0
    for idx in range(entry_count):
        pos = ifd0_offset + 2 + idx * 12
        if pos + 12 > len(tiff_data):
            break
        tag, typ, cnt = struct.unpack_from(f"{endian}HHI", tiff_data, pos)
        if cnt != 1 or typ not in (3, 4):
            continue
        val = (
            struct.unpack_from(f"{endian}H", tiff_data, pos + 8)[0]
            if typ == 3
            else struct.unpack_from(f"{endian}I", tiff_data, pos + 8)[0]
        )
        if tag == 0x0100:
            width = int(val)
        elif tag == 0x0101:
            height = int(val)
        if width > 0 and height > 0:
            return width, height
    return None


def _probe_header_dimensions(data: bytes) -> tuple[int, int] | None:
    """Inspect image container header dimensions before invoking native decoders."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        dw, dh = struct.unpack(">II", data[16:24])
        return int(dw), int(dh)
    if len(data) >= 26 and data[:2] == b"BM":
        dib_size = struct.unpack("<I", data[14:18])[0]
        if dib_size >= 40:
            dw, dh = struct.unpack("<ii", data[18:26])
            return abs(int(dw)), abs(int(dh))
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        dw, dh = struct.unpack("<HH", data[6:10])
        return int(dw), int(dh)
    if len(data) >= 8 and data[:4] in (b"II*\x00", b"MM\x00*"):
        return _probe_tiff_dimensions(data)
    return None


def _read_ifd_tags(
    tiff_data: bytes, endian: str, ifd_offset: int
) -> tuple[dict[int, str], int | None]:
    """Read ASCII tags and optional ExifIFD pointer from a TIFF IFD safely."""
    tags: dict[int, str] = {}
    exif_ifd_offset: int | None = None
    if ifd_offset < 8 or ifd_offset + 2 > len(tiff_data):
        return tags, exif_ifd_offset

    entry_count = min(struct.unpack_from(f"{endian}H", tiff_data, ifd_offset)[0], 256)
    for idx in range(entry_count):
        pos = ifd_offset + 2 + idx * 12
        if pos + 12 > len(tiff_data):
            break
        tag, typ, cnt, val_or_off = struct.unpack_from(f"{endian}HHII", tiff_data, pos)
        if tag == 0x8769 and typ == 4 and cnt == 1:
            exif_ifd_offset = int(val_or_off)
            continue
        if typ == 2 and 0 < cnt <= 256:
            if cnt <= 4:
                raw = tiff_data[pos + 8 : pos + 8 + cnt]
            elif val_or_off + cnt <= len(tiff_data):
                raw = tiff_data[val_or_off : val_or_off + cnt]
            else:
                continue
            decoded = raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
            if decoded:
                tags[tag] = "".join(ch if ch >= " " else " " for ch in decoded)
    return tags, exif_ifd_offset


def _extract_exif_metadata(data: bytes, ext: str) -> dict[str, str]:
    """Extract safe EXIF Make/Model/DateTimeOriginal tags without native EXIF libraries."""
    tiff_data: bytes | None = None
    if ext in ("jpg", "jpeg") and len(data) >= 4 and data[:2] == b"\xff\xd8":
        pos = 2
        limit = min(len(data), 128 * 1024)
        while pos + 4 <= limit:
            if data[pos] != 0xFF:
                break
            marker = data[pos + 1]
            pos += 2
            if marker in (0xD8, 0xD9, 0xDA):  # SOI, EOI, SOS
                break
            if marker == 0x00 or (0xD0 <= marker <= 0xD7):
                continue
            seg_len = struct.unpack_from(">H", data, pos)[0]
            if seg_len < 2 or pos + seg_len > limit:
                break
            if marker == 0xE1 and seg_len >= 8 and data[pos + 2 : pos + 8] == b"Exif\x00\x00":
                tiff_data = data[pos + 8 : pos + seg_len]
                break
            pos += seg_len
    elif ext in ("tif", "tiff") and len(data) >= 8:
        tiff_data = data

    if not tiff_data or len(tiff_data) < 8:
        return {}
    if tiff_data[:4] == b"II*\x00":
        endian = "<"
    elif tiff_data[:4] == b"MM\x00*":
        endian = ">"
    else:
        return {}

    ifd0_offset = struct.unpack_from(f"{endian}I", tiff_data, 4)[0]
    ifd0_tags, exif_offset = _read_ifd_tags(tiff_data, endian, ifd0_offset)
    exif_tags: dict[int, str] = {}
    if exif_offset is not None:
        exif_tags, _ = _read_ifd_tags(tiff_data, endian, exif_offset)

    out: dict[str, str] = {}
    if 0x010F in ifd0_tags:
        out["camera_make"] = ifd0_tags[0x010F]
    if 0x0110 in ifd0_tags:
        out["camera_model"] = ifd0_tags[0x0110]
    if 0x9003 in exif_tags:
        out["date_time_original"] = exif_tags[0x9003]
    elif 0x0132 in ifd0_tags:
        out["date_time_original"] = ifd0_tags[0x0132]
    return out


def preview_image(data: bytes, ext: str, max_dim: int) -> dict[str, Any]:
    """Check dimensions before decode via QImageReader and return downscaled PNG base64."""
    QImageReader.setAllocationLimit(MAX_DECODE_ALLOC_MIB)

    probed = _probe_header_dimensions(data)
    if probed is not None:
        pw, ph = probed
        if (
            pw <= 0
            or ph <= 0
            or pw > MAX_DECODE_DIM
            or ph > MAX_DECODE_DIM
            or (pw * ph) > MAX_DECODE_PIXELS
        ):
            return {
                "success": False,
                "preview_type": "error",
                "error": (
                    f"Image dimensions ({pw}x{ph}) exceed safe preview limits "
                    f"(max {MAX_DECODE_DIM}px / {MAX_DECODE_PIXELS:,} pixels)."
                ),
            }

    in_buf = QBuffer()
    in_buf.setData(data)
    in_buf.open(QIODevice.OpenModeFlag.ReadOnly)
    fmt_bytes = ext.encode("ascii", errors="ignore") if ext else b""
    reader = QImageReader(in_buf, fmt_bytes) if fmt_bytes else QImageReader(in_buf)

    declared_size = reader.size()
    if declared_size.isValid():
        dw, dh = declared_size.width(), declared_size.height()
        if (
            dw <= 0
            or dh <= 0
            or dw > MAX_DECODE_DIM
            or dh > MAX_DECODE_DIM
            or (dw * dh) > MAX_DECODE_PIXELS
        ):
            return {
                "success": False,
                "preview_type": "error",
                "error": (
                    f"Image dimensions ({dw}x{dh}) exceed safe preview limits "
                    f"(max {MAX_DECODE_DIM}px / {MAX_DECODE_PIXELS:,} pixels)."
                ),
            }

    img = reader.read()
    in_buf.close()
    if img.isNull():
        err_detail = reader.errorString() or "stream may be corrupt or truncated"
        return {
            "success": False,
            "preview_type": "error",
            "error": f"Failed to decode image data: {err_detail}.",
        }

    w, h = img.width(), img.height()
    if w <= 0 or h <= 0 or w > MAX_DECODE_DIM or h > MAX_DECODE_DIM or (w * h) > MAX_DECODE_PIXELS:
        return {
            "success": False,
            "preview_type": "error",
            "error": f"Decoded dimensions out of bounds: {w}x{h}",
        }

    # Downscale if exceeding max_dim
    if w > max_dim or h > max_dim:
        img = img.scaled(
            max_dim,
            max_dim,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

    # Encode to PNG base64
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")  # type: ignore[call-overload]
    png_bytes = buf.data().data()
    buf.close()

    b64_str = base64.b64encode(png_bytes).decode("ascii")
    metadata: dict[str, Any] = {
        "width": w,
        "height": h,
        "display_width": img.width(),
        "display_height": img.height(),
        "format": ext.upper(),
    }
    exif_meta = _extract_exif_metadata(data, ext)
    metadata.update(exif_meta)

    return {
        "success": True,
        "preview_type": "image",
        "metadata": metadata,
        "image_b64": b64_str,
    }


_RTF_SKIP_DESTINATIONS = frozenset(
    {
        "fonttbl",
        "colortbl",
        "stylesheet",
        "info",
        "pict",
        "object",
        "header",
        "footer",
        "headerl",
        "headerr",
        "headerf",
        "footerl",
        "footerr",
        "footerf",
        "fldinst",
        "datafield",
        "themedata",
        "colorschememapping",
        "latentstyles",
        "datastore",
    }
)


def _strip_rtf_to_text(rtf_text: str) -> str:
    """Extract readable plain text from RTF markup in linear time without executing macros."""
    out: list[str] = []
    stack: list[tuple[bool, int]] = []
    skip = False
    uc_count = 1
    skip_chars = 0
    i = 0
    n = len(rtf_text)

    while i < n:
        ch = rtf_text[i]
        if ch == "{":
            stack.append((skip, uc_count))
            i += 1
            continue
        if ch == "}":
            if stack:
                skip, uc_count = stack.pop()
            skip_chars = 0
            i += 1
            continue
        if ch == "\\":
            i += 1
            if i >= n:
                break
            nxt = rtf_text[i]
            if nxt in ("\\", "{", "}"):
                if not skip:
                    if skip_chars > 0:
                        skip_chars -= 1
                    else:
                        out.append(nxt)
                i += 1
                continue
            if nxt == "*":
                skip = True
                i += 1
                continue
            if nxt == "'":
                hex_part = rtf_text[i + 1 : i + 3]
                i += 3
                if len(hex_part) == 2 and not skip:
                    with contextlib.suppress(ValueError):
                        out.append(bytes([int(hex_part, 16)]).decode("cp1252", errors="replace"))
                continue
            if nxt == "~":
                if not skip:
                    out.append(" ")
                i += 1
                continue
            if nxt == "_":
                if not skip:
                    out.append("-")
                i += 1
                continue
            if nxt in ("\r", "\n"):
                if not skip:
                    out.append("\n")
                i += 1
                continue

            word_start = i
            while i < n and rtf_text[i].isalpha():
                i += 1
            word = rtf_text[word_start:i]
            param_start = i
            if i < n and (rtf_text[i] == "-" or rtf_text[i].isdigit()):
                if rtf_text[i] == "-":
                    i += 1
                while i < n and rtf_text[i].isdigit():
                    i += 1
            param_str = rtf_text[param_start:i]
            if i < n and rtf_text[i] == " ":
                i += 1

            if word in _RTF_SKIP_DESTINATIONS:
                skip = True
            elif word == "uc" and param_str.lstrip("-").isdigit():
                uc_count = max(0, int(param_str))
            elif word == "u" and param_str.lstrip("-").isdigit():
                codepoint = int(param_str)
                if codepoint < 0:
                    codepoint += 65536
                if not skip and 0 <= codepoint <= 0x10FFFF:
                    out.append(chr(codepoint))
                skip_chars = uc_count
            elif not skip:
                if word in ("par", "line"):
                    out.append("\n")
                elif word == "tab":
                    out.append("\t")
            continue

        if ch in ("\r", "\n"):
            i += 1
            continue
        if not skip:
            if skip_chars > 0:
                skip_chars -= 1
            else:
                out.append(ch)
        i += 1

    return "".join(out).strip()


def preview_text(data: bytes, ext: str) -> dict[str, Any]:
    """Decode text and sanitize control characters (with RTF markup cleanup)."""
    snippet = data[: 64 * 1024]
    try:
        text = snippet.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        text = snippet.decode("latin-1", errors="replace")
        encoding = "latin-1"

    is_rtf = ext == "rtf" or text.lstrip().startswith("{\\rtf")
    if is_rtf:
        text = _strip_rtf_to_text(text)

    # Sanitize control characters except newline and tab
    sanitized = "".join(ch if ch in ("\n", "\r", "\t") or ch >= " " else " " for ch in text)
    lines = sanitized.splitlines()

    metadata: dict[str, Any] = {
        "lines_count": len(lines),
        "bytes_previewed": len(snippet),
        "encoding": encoding,
    }
    if is_rtf:
        metadata["format"] = "Rich Text Format (RTF)"

    return {
        "success": True,
        "preview_type": "text",
        "metadata": metadata,
        "content": sanitized,
    }


def _parse_isobmff_metadata(data: bytes, metadata: dict[str, Any]) -> None:
    """Extract ISO BMFF major brand and mvhd duration safely."""
    if len(data) >= 16 and data[4:8] == b"ftyp":
        brand = data[8:12].decode("ascii", errors="replace").strip()
        if brand:
            metadata["major_brand"] = brand

    mvhd_pos = data.find(b"mvhd")
    if mvhd_pos != -1 and len(data) >= mvhd_pos + 24:
        version = data[mvhd_pos + 4]
        if version == 0:
            timescale = struct.unpack(">I", data[mvhd_pos + 16 : mvhd_pos + 20])[0]
            duration = struct.unpack(">I", data[mvhd_pos + 20 : mvhd_pos + 24])[0]
        elif version == 1 and len(data) >= mvhd_pos + 36:
            timescale = struct.unpack(">I", data[mvhd_pos + 24 : mvhd_pos + 28])[0]
            duration = struct.unpack(">Q", data[mvhd_pos + 28 : mvhd_pos + 36])[0]
        else:
            timescale = 0
            duration = 0
        if timescale > 0:
            dur_sec = duration / timescale
            metadata["duration"] = f"{dur_sec:.1f} seconds"


def preview_audio(data: bytes, ext: str) -> dict[str, Any]:
    """Extract audio container metadata without audio playback."""
    if ext == "m4a":
        metadata: dict[str, Any] = {"format": "M4A / AAC Audio"}
        _parse_isobmff_metadata(data, metadata)
        return {
            "success": True,
            "preview_type": "audio",
            "metadata": metadata,
        }

    if ext == "wav" and len(data) >= 36 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        # Parse fmt chunk
        fmt_idx = data.find(b"fmt ")
        if fmt_idx != -1 and len(data) >= fmt_idx + 24:
            channels = struct.unpack("<H", data[fmt_idx + 10 : fmt_idx + 12])[0]
            sample_rate = struct.unpack("<I", data[fmt_idx + 12 : fmt_idx + 16])[0]
            byte_rate = struct.unpack("<I", data[fmt_idx + 16 : fmt_idx + 20])[0]
            bits_per_sample = struct.unpack("<H", data[fmt_idx + 22 : fmt_idx + 24])[0]

            duration_sec = 0.0
            data_idx = data.find(b"data")
            if data_idx != -1 and len(data) >= data_idx + 8 and byte_rate > 0:
                data_len = struct.unpack("<I", data[data_idx + 4 : data_idx + 8])[0]
                duration_sec = round(data_len / byte_rate, 2)

            return {
                "success": True,
                "preview_type": "audio",
                "metadata": {
                    "format": "WAV (PCM)",
                    "channels": "Stereo"
                    if channels == 2
                    else "Mono"
                    if channels == 1
                    else str(channels),
                    "sample_rate": f"{sample_rate:,} Hz",
                    "bits_per_sample": f"{bits_per_sample}-bit",
                    "duration": f"{duration_sec:.1f} seconds" if duration_sec > 0 else "Unknown",
                },
            }

    # MP3 metadata
    has_id3 = data[:3] == b"ID3"
    title, artist, album = "", "", ""
    if has_id3 and len(data) >= 10:
        # Simple ID3 tag search
        for tag, attr in [
            (b"TIT2", "title"),
            (b"TPE1", "artist"),
            (b"TALB", "album"),
        ]:
            pos = data.find(tag, 10, min(len(data), 4096))
            if pos != -1 and len(data) >= pos + 10:
                sz = struct.unpack(">I", data[pos + 4 : pos + 8])[0]
                if 0 < sz < 256 and len(data) >= pos + 10 + sz:
                    val = (
                        data[pos + 10 : pos + 10 + sz]
                        .decode("utf-8", errors="ignore")
                        .strip("\x00")
                    )
                    if attr == "title":
                        title = val
                    elif attr == "artist":
                        artist = val
                    elif attr == "album":
                        album = val

    return {
        "success": True,
        "preview_type": "audio",
        "metadata": {
            "format": "MP3 Audio",
            "title": title or "Unknown",
            "artist": artist or "Unknown",
            "album": album or "Unknown",
            "id3_present": "Yes" if has_id3 else "No",
        },
    }


def preview_video(data: bytes, ext: str) -> dict[str, Any]:
    """Extract video container metadata without video decoding."""
    metadata: dict[str, Any] = {"format": ext.upper()}

    if ext in ("mp4", "mov"):
        _parse_isobmff_metadata(data, metadata)

    elif ext == "avi" and len(data) >= 32 and data[:4] == b"RIFF" and data[8:12] == b"AVI ":
        # Search for avih
        avih_pos = data.find(b"avih")
        if avih_pos != -1 and len(data) >= avih_pos + 44:
            w = struct.unpack("<I", data[avih_pos + 36 : avih_pos + 40])[0]
            h = struct.unpack("<I", data[avih_pos + 40 : avih_pos + 44])[0]
            metadata["dimensions"] = f"{w}x{h} px"

    return {
        "success": True,
        "preview_type": "video",
        "metadata": metadata,
    }


def _format_sqlite_cell(val: Any) -> str:
    """Format a SQLite cell value with strict length bounding."""
    if val is None:
        return "NULL"
    if isinstance(val, bytes):
        return f"<BLOB {len(val)} B>"
    text = str(val)
    cleaned = "".join(ch if ch >= " " else " " for ch in text)
    if len(cleaned) > _MAX_SQLITE_CELL_CHARS:
        return cleaned[: _MAX_SQLITE_CELL_CHARS - 3] + "..."
    return cleaned


def preview_sqlite(data: bytes) -> dict[str, Any]:
    """Inspect SQLite database header and in-memory schema/sample rows safely."""
    if len(data) < 100 or data[:16] != b"SQLite format 3\x00":
        return {
            "success": False,
            "preview_type": "error",
            "error": "Invalid SQLite database signature",
        }

    raw_page_size = struct.unpack(">H", data[16:18])[0]
    page_size = 65536 if raw_page_size == 1 else raw_page_size
    page_count = struct.unpack(">I", data[28:32])[0]
    encoding_code = struct.unpack(">I", data[56:60])[0]
    enc_name = {1: "UTF-8", 2: "UTF-16le", 3: "UTF-16be"}.get(encoding_code, "Unknown")

    metadata: dict[str, Any] = {
        "format": "SQLite 3 Database",
        "page_size": f"{page_size} bytes",
        "total_pages": str(page_count),
        "total_size": f"{page_size * page_count:,} bytes",
        "text_encoding": enc_name,
    }

    entries: list[dict[str, Any]] = []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA query_only = ON;")
        with contextlib.suppress(sqlite3.Error):
            conn.execute("PRAGMA trusted_schema = OFF;")
        conn.deserialize(data)

        table_rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name LIMIT ?;",
            (_MAX_SQLITE_TABLES,),
        ).fetchall()

        table_names = [str(r[0]) for r in table_rows]
        for tname in table_names:
            quoted = '"' + tname.replace('"', '""') + '"'
            count_row = conn.execute(f"SELECT COUNT(*) FROM {quoted};").fetchone()
            row_count = int(count_row[0]) if count_row else 0
            cur = conn.execute(f"SELECT * FROM {quoted} LIMIT ?;", (_MAX_SQLITE_SAMPLE_ROWS,))
            cols = [str(desc[0]) for desc in (cur.description or [])]
            sample_rows = [[_format_sqlite_cell(cell) for cell in row] for row in cur.fetchall()]
            entries.append(
                {
                    "table": tname,
                    "row_count": row_count,
                    "columns": cols,
                    "sample_rows": sample_rows,
                }
            )

        metadata["schema_status"] = "Decoded in-memory"
        metadata["table_count"] = len(entries)
        if table_names:
            metadata["tables"] = ", ".join(table_names[:10])
    except (sqlite3.Error, ValueError, OSError):
        metadata["schema_status"] = "Header only (corrupt, truncated, or encrypted payload)"
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    return {
        "success": True,
        "preview_type": "sqlite",
        "metadata": metadata,
        "entries": entries,
    }


def _decode_pdf_string(raw: bytes) -> str:
    """Decode a PDF literal or hex string into sanitized text."""
    if raw.startswith(b"\xfe\xff"):
        text = raw[2:].decode("utf-16-be", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    return "".join(ch if ch >= " " else " " for ch in text).strip()


def preview_pdf(data: bytes) -> dict[str, Any]:
    """Inspect PDF version, page count, and Info dictionary safely without rendering."""
    sig_pos = data.find(b"%PDF-", 0, 1024)
    if sig_pos == -1:
        return {
            "success": False,
            "preview_type": "error",
            "error": "Invalid PDF signature",
        }

    header_line = data[sig_pos : sig_pos + 24].splitlines()[0].decode("ascii", errors="replace")
    version = header_line.removeprefix("%PDF-").strip()
    has_eof = b"%%EOF" in data[-2048:] if len(data) > 2048 else b"%%EOF" in data
    is_encrypted = bool(re.search(rb"/Encrypt\b", data))

    # Page count: check /Pages /Count first, then fall back to /Type /Page occurrences
    page_counts = [
        int(m.group(1)) for m in re.finditer(rb"/Type\s*/Pages\b[^>]{0,256}?/Count\s+(\d+)", data)
    ]
    if not page_counts:
        page_counts = [int(m.group(1)) for m in re.finditer(rb"/Count\s+(\d+)", data)]
    if page_counts:
        page_count = max(page_counts)
    else:
        page_count = len(re.findall(rb"/Type\s*/Page(?![sA-Za-z0-9])", data))

    info: dict[str, str] = {}
    info_pat = re.compile(
        rb"/(Title|Author|Creator|Producer)\s*(?:\(([^()]{0,512})\)|<([0-9a-fA-F\s]{2,1024})>)"
    )
    for match in info_pat.finditer(data):
        key = match.group(1).decode("ascii").lower()
        if key in info:
            continue
        if match.group(2) is not None:
            raw_val = (
                match.group(2)
                .replace(b"\\n", b"\n")
                .replace(b"\\r", b" ")
                .replace(b"\\t", b"\t")
                .replace(b"\\(", b"(")
                .replace(b"\\)", b")")
                .replace(b"\\\\", b"\\")
            )
            val = _decode_pdf_string(raw_val)
        else:
            hex_clean = re.sub(rb"\s+", b"", match.group(3) or b"")
            if len(hex_clean) % 2 == 1:
                hex_clean += b"0"
            try:
                val = _decode_pdf_string(bytes.fromhex(hex_clean.decode("ascii")))
            except ValueError:
                val = ""
        if val:
            info[key] = val

    return {
        "success": True,
        "preview_type": "pdf",
        "metadata": {
            "format": f"PDF {version}" if version else "PDF Document",
            "pdf_version": version or "Unknown",
            "page_count": str(page_count),
            "title": info.get("title", "Not specified"),
            "author": info.get("author", "Not specified"),
            "creator": info.get("creator", "Not specified"),
            "producer": info.get("producer", "Not specified"),
            "encrypted": "Yes" if is_encrypted else "No",
            "eof_marker": "Present" if has_eof else "Missing (possibly truncated)",
            "size_bytes": len(data),
        },
    }


def _extract_xml_text_safe(xml_bytes: bytes) -> str:
    """Parse XML bytes safely (rejecting DTD/entities) and return readable text."""
    if not xml_bytes or len(xml_bytes) > _MAX_XML_UNCOMPRESSED_BYTES:
        return ""
    head_upper = xml_bytes[:4096].upper()
    if b"<!DOCTYPE" in head_upper or b"<!ENTITY" in head_upper:
        return ""

    root = ET.fromstring(xml_bytes)
    parts: list[str] = []
    total_len = 0
    block_tags = {"p", "tr", "row", "si", "h", "br"}
    for elem in root.iter():
        tag_local = elem.tag.rsplit("}", 1)[-1].lower()
        if elem.text:
            chunk = elem.text.strip()
            if chunk:
                parts.append(chunk)
                total_len += len(chunk) + 1
        if tag_local in block_tags and parts and parts[-1] != "\n":
            parts.append("\n")
        if total_len >= _MAX_DOCUMENT_TEXT_CHARS:
            break

    joined = " ".join(p if p != "\n" else "\n" for p in parts)
    cleaned_lines = [line.strip() for line in joined.splitlines() if line.strip()]
    result = "\n".join(cleaned_lines)
    return result[:_MAX_DOCUMENT_TEXT_CHARS]


def _read_bounded_zip_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes | None:
    """Read a ZIP member safely enforcing declared and streamed uncompressed size bounds."""
    if info.file_size > _MAX_XML_UNCOMPRESSED_BYTES:
        return None
    with zf.open(info, "r") as member_stream:
        raw = member_stream.read(_MAX_XML_UNCOMPRESSED_BYTES + 1)
    if len(raw) > _MAX_XML_UNCOMPRESSED_BYTES:
        return None
    return raw


def preview_zip(data: bytes, ext: str) -> dict[str, Any]:
    """Inspect ZIP/OOXML/ODF archives with Zip-Slip, Zip-Bomb, and XML safety."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infolist = zf.infolist()
            total_entries = len(infolist)
            entries: list[dict[str, Any]] = []

            has_zip_slip = False
            total_uncompressed = 0
            info_by_name: dict[str, zipfile.ZipInfo] = {}
            for item in infolist:
                norm_parts = item.filename.replace("\\", "/").split("/")
                if (
                    item.filename.startswith(("/", "\\"))
                    or ".." in norm_parts
                    or (len(item.filename) >= 2 and item.filename[1] == ":")
                ):
                    has_zip_slip = True
                total_uncompressed += max(0, item.file_size)
                info_by_name[item.filename] = item
                if len(entries) < 500:
                    entries.append(
                        {
                            "name": item.filename,
                            "size": item.file_size,
                            "compressed": item.compress_size,
                        }
                    )

            names = set(info_by_name.keys())
            doc_type = "ZIP Archive"
            xml_targets: list[str] = []

            if "word/document.xml" in names:
                doc_type = "Microsoft Word Document (.docx)"
                xml_targets = ["word/document.xml"]
            elif "xl/workbook.xml" in names:
                doc_type = "Microsoft Excel Spreadsheet (.xlsx)"
                if "xl/sharedStrings.xml" in names:
                    xml_targets.append("xl/sharedStrings.xml")
                if "xl/worksheets/sheet1.xml" in names:
                    xml_targets.append("xl/worksheets/sheet1.xml")
            elif "ppt/presentation.xml" in names:
                doc_type = "Microsoft PowerPoint Presentation (.pptx)"
                slide_names = sorted(
                    n for n in names if n.startswith("ppt/slides/slide") and n.endswith(".xml")
                )
                xml_targets = slide_names[:5]
            elif "content.xml" in names and ext in ("odt", "ods", "odp"):
                doc_type = {
                    "odt": "OpenDocument Text (.odt)",
                    "ods": "OpenDocument Spreadsheet (.ods)",
                    "odp": "OpenDocument Presentation (.odp)",
                }[ext]
                xml_targets = ["content.xml"]

            extracted_chunks: list[str] = []
            if (
                xml_targets
                and not has_zip_slip
                and total_uncompressed <= _MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES
            ):
                for target_name in xml_targets:
                    member_info = info_by_name.get(target_name)
                    if member_info is None:
                        continue
                    try:
                        xml_bytes = _read_bounded_zip_member(zf, member_info)
                        if xml_bytes:
                            txt = _extract_xml_text_safe(xml_bytes)
                            if txt:
                                extracted_chunks.append(txt)
                    except (ET.ParseError, zipfile.BadZipFile, RuntimeError, ValueError):
                        continue

            is_document = bool(xml_targets)
            extracted_text = "\n\n".join(extracted_chunks)[:_MAX_DOCUMENT_TEXT_CHARS]
            return {
                "success": True,
                "preview_type": "document" if is_document else "archive",
                "metadata": {
                    "document_type": doc_type,
                    "total_entries": total_entries,
                    "shown_entries": len(entries),
                    "zip_slip_risk": "DETECTED (Dangerous)" if has_zip_slip else "None",
                    "total_uncompressed_bytes": total_uncompressed,
                },
                "content": extracted_text,
                "entries": entries,
            }
    except Exception as exc:
        return {
            "success": False,
            "preview_type": "error",
            "error": f"Failed to parse ZIP structure: {exc}",
        }


def main(argv: list[str] | None = None) -> int:
    """Main worker entry point invoked as an isolated subprocess."""
    ext = "bin"
    max_dim = MAX_IMAGE_DIM
    args_list = argv if argv is not None else sys.argv[1:]
    for arg in args_list:
        if arg.startswith("--ext="):
            ext = arg.split("=", 1)[1].lower().lstrip(".")
        elif arg.startswith("--max-dim="):
            with contextlib.suppress(ValueError):
                max_dim = int(arg.split("=", 1)[1])

    try:
        # Read raw candidate bytes from stdin
        raw_data = sys.stdin.buffer.read(MAX_PREVIEW_INPUT_BYTES)
        if not raw_data:
            res = {
                "success": False,
                "preview_type": "error",
                "error": "Empty input buffer (0 bytes)",
            }
            print(json.dumps(res))
            return 0

        # Route by format category
        qt_image_formats = {
            bytes(fmt.data()).decode("ascii", errors="ignore").lower()
            for fmt in QImageReader.supportedImageFormats()
        }
        image_exts = {"jpg", "jpeg", "png", "gif", "bmp", "webp"}
        if "tif" in qt_image_formats or "tiff" in qt_image_formats:
            image_exts.update({"tif", "tiff"})

        if ext in image_exts:
            res = preview_image(raw_data, ext, max_dim)
        elif ext in ("txt", "log", "csv", "json", "xml", "ini", "md", "py", "c", "h", "rtf"):
            res = preview_text(raw_data, ext)
        elif ext in ("wav", "mp3", "m4a"):
            res = preview_audio(raw_data, ext)
        elif ext in ("mp4", "mov", "avi"):
            res = preview_video(raw_data, ext)
        elif ext == "pdf":
            res = preview_pdf(raw_data)
        elif ext in ("sqlite", "db", "sqlite3"):
            res = preview_sqlite(raw_data)
        elif ext in ("zip", "docx", "xlsx", "pptx", "odt", "ods", "odp"):
            res = preview_zip(raw_data, ext)
        else:
            # Generic binary preview
            res = {
                "success": True,
                "preview_type": "metadata",
                "metadata": {
                    "format": f"Binary Data ({ext.upper()})",
                    "preview_bytes": len(raw_data),
                    "hex_sample": raw_data[:32].hex(" ").upper(),
                },
            }

        print(json.dumps(res))
        return 0
    except Exception as exc:
        err_res = {
            "success": False,
            "preview_type": "error",
            "error": f"Worker internal error: {exc}",
        }
        print(json.dumps(err_res))
        return 0


if __name__ == "__main__":
    sys.exit(main())
