"""Pure-Python read-only [MS-XCA] LZNT1 decompressor and NTFS compression-unit streaming."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence

_LZNT1_CHUNK_MAX_UNCOMPRESSED = 4096
_LZNT1_FLAG_COMPRESSED = 0x8000
_LZNT1_LENGTH_MASK = 0x0FFF


class Lznt1DecompressionError(ValueError):
    """Raised when an LZNT1 compressed stream is malformed, truncated, or exceeds limits."""


def _copy_match(out: bytearray, displacement: int, length: int) -> None:
    """Copy `length` bytes from `displacement` bytes back, handling overlapping matches."""
    src = len(out) - displacement
    if displacement >= length:
        out.extend(out[src : src + length])
        return

    remaining = length
    while remaining > 0:
        step = min(remaining, len(out) - src)
        out.extend(out[src : src + step])
        remaining -= step


def decompress_lznt1(compressed_bytes: bytes, max_output_bytes: int) -> bytes:
    """Decompress a [MS-XCA] LZNT1 byte stream with strict output and offset bounds.

    Args:
        compressed_bytes: Raw LZNT1 chunk stream bytes.
        max_output_bytes: Hard upper bound on decompressed output size (bomb guard).

    Returns:
        Decompressed bytes, at most ``max_output_bytes`` bytes long.

    Raises:
        ValueError: If ``max_output_bytes`` is negative.
        Lznt1DecompressionError: If chunk headers, copy tokens, or sizes are invalid.
    """
    if max_output_bytes < 0:
        raise ValueError(f"max_output_bytes cannot be negative: {max_output_bytes}")
    if max_output_bytes == 0 or not compressed_bytes:
        return b""

    out = bytearray()
    pos = 0
    total_len = len(compressed_bytes)

    while pos + 2 <= total_len:
        hdr = int.from_bytes(compressed_bytes[pos : pos + 2], "little")
        pos += 2
        if hdr == 0:
            break

        payload_len = (hdr & _LZNT1_LENGTH_MASK) + 1
        is_compressed = bool(hdr & _LZNT1_FLAG_COMPRESSED)
        if pos + payload_len > total_len:
            raise Lznt1DecompressionError(
                f"Truncated LZNT1 chunk: need {payload_len} B at offset {pos}, "
                f"have {total_len - pos} B"
            )

        chunk_end = pos + payload_len
        if not is_compressed:
            remaining = max_output_bytes - len(out)
            if remaining <= 0:
                break
            take = min(payload_len, remaining)
            out.extend(compressed_bytes[pos : pos + take])
            pos = chunk_end
            if len(out) >= max_output_bytes:
                break
            continue

        chunk_out_start = len(out)
        while pos < chunk_end:
            tag = compressed_bytes[pos]
            pos += 1
            for bit in range(8):
                if pos >= chunk_end:
                    break
                if (tag & (1 << bit)) == 0:
                    if len(out) >= max_output_bytes:
                        raise Lznt1DecompressionError(
                            f"LZNT1 output exceeds max_output_bytes ({max_output_bytes})"
                        )
                    if len(out) - chunk_out_start >= _LZNT1_CHUNK_MAX_UNCOMPRESSED:
                        raise Lznt1DecompressionError(
                            f"LZNT1 chunk output exceeds {_LZNT1_CHUNK_MAX_UNCOMPRESSED} bytes"
                        )
                    out.append(compressed_bytes[pos])
                    pos += 1
                else:
                    if pos + 2 > chunk_end:
                        raise Lznt1DecompressionError("Truncated LZNT1 copy token")
                    token = int.from_bytes(compressed_bytes[pos : pos + 2], "little")
                    pos += 2

                    pos_in_chunk = len(out) - chunk_out_start
                    if pos_in_chunk <= 0:
                        raise Lznt1DecompressionError("LZNT1 copy token at start of chunk")

                    disp_bits = max(4, (pos_in_chunk - 1).bit_length())
                    len_bits = 16 - disp_bits
                    displacement = (token >> len_bits) + 1
                    length = (token & ((1 << len_bits) - 1)) + 3

                    if displacement <= 0 or displacement > pos_in_chunk:
                        raise Lznt1DecompressionError(
                            f"Invalid LZNT1 displacement {displacement} at chunk pos {pos_in_chunk}"
                        )
                    if pos_in_chunk + length > _LZNT1_CHUNK_MAX_UNCOMPRESSED:
                        raise Lznt1DecompressionError(
                            f"LZNT1 chunk output exceeds {_LZNT1_CHUNK_MAX_UNCOMPRESSED} bytes"
                        )
                    if len(out) + length > max_output_bytes:
                        raise Lznt1DecompressionError(
                            f"LZNT1 output exceeds max_output_bytes ({max_output_bytes})"
                        )
                    _copy_match(out, displacement, length)

    return bytes(out)


def split_extents_into_compression_units(
    extents: Sequence[tuple[int, int]],
    cu_bytes: int,
) -> list[list[tuple[int, int]]]:
    """Partition cluster-aligned (offset, length) extents into compression units of `cu_bytes`."""
    if cu_bytes <= 0:
        raise Lznt1DecompressionError(f"Invalid compression unit byte size: {cu_bytes}")

    units: list[list[tuple[int, int]]] = []
    ext_idx = 0
    ext_pos = 0

    while ext_idx < len(extents):
        cu_parts: list[tuple[int, int]] = []
        cu_collected = 0
        while cu_collected < cu_bytes and ext_idx < len(extents):
            off, length = extents[ext_idx]
            avail = length - ext_pos
            if avail <= 0:
                ext_idx += 1
                ext_pos = 0
                continue
            take = min(avail, cu_bytes - cu_collected)
            part_off = -1 if off < 0 else off + ext_pos
            cu_parts.append((part_off, take))
            cu_collected += take
            ext_pos += take
            if ext_pos >= length:
                ext_idx += 1
                ext_pos = 0
        if cu_parts:
            units.append(cu_parts)
    return units


def _read_allocated_parts(
    read_fn: Callable[[int, int], bytes],
    cu_parts: Sequence[tuple[int, int]],
    max_bytes: int,
    chunk_size: int = 64 * 1024,
) -> bytes | None:
    """Read up to `max_bytes` from allocated parts; returns None on truncated read."""
    buf = bytearray()
    remaining = max_bytes
    for off, length in cu_parts:
        if off < 0 or remaining <= 0:
            continue
        to_read = min(length, remaining)
        pos = 0
        while pos < to_read:
            step = min(chunk_size, to_read - pos)
            chunk = read_fn(off + pos, step)
            if len(chunk) < step:
                return None
            buf.extend(chunk)
            pos += step
        remaining -= to_read
    return bytes(buf)


def decode_compression_unit(
    read_fn: Callable[[int, int], bytes],
    cu_parts: Sequence[tuple[int, int]],
    target_cu_out: int,
    chunk_size: int = 64 * 1024,
) -> bytes | None:
    """Decode one NTFS compression unit into up to `target_cu_out` uncompressed bytes.

    Returns ``None`` if a disk read was truncated or incomplete.
    Raises ``Lznt1DecompressionError`` on corrupt LZNT1 data or invalid sparse layout.
    """
    if target_cu_out <= 0:
        return b""

    has_sparse = any(off < 0 for off, _ in cu_parts)
    has_alloc = any(off >= 0 for off, _ in cu_parts)

    if not has_alloc:
        return b"\x00" * target_cu_out

    if not has_sparse:
        return _read_allocated_parts(read_fn, cu_parts, target_cu_out, chunk_size=chunk_size)

    seen_sparse = False
    alloc_total = 0
    for off, length in cu_parts:
        if off < 0:
            seen_sparse = True
        elif seen_sparse:
            raise Lznt1DecompressionError(
                "Invalid NTFS compression unit: allocated run after sparse run"
            )
        else:
            alloc_total += length

    compressed_raw = _read_allocated_parts(read_fn, cu_parts, alloc_total, chunk_size=chunk_size)
    if compressed_raw is None:
        return None
    return decompress_lznt1(compressed_raw, max_output_bytes=target_cu_out)


def iter_ntfs_compressed_extents(
    read_fn: Callable[[int, int], bytes],
    extents: Sequence[tuple[int, int]],
    cluster_size: int,
    cu_clusters: int,
    real_size: int,
    initialized_size: int | None = None,
    chunk_size: int = 64 * 1024,
    max_bytes: int | None = None,
) -> Iterator[bytes]:
    """Stream decompressed bytes from NTFS LZNT1 compression-unit extents."""
    if real_size <= 0 or (max_bytes is not None and max_bytes <= 0):
        return
    if cluster_size <= 0 or cu_clusters <= 0:
        raise Lznt1DecompressionError(
            f"Invalid NTFS compression geometry: cluster_size={cluster_size}, cu={cu_clusters}"
        )

    cu_bytes = cluster_size * cu_clusters
    full_init_limit = (
        real_size if initialized_size is None else min(real_size, max(0, initialized_size))
    )
    emit_limit = real_size if max_bytes is None else min(real_size, max_bytes)
    step_size = max(1, chunk_size)

    ext_idx = 0
    ext_pos = 0
    cu_emitted = 0
    total_yielded = 0

    while cu_emitted < full_init_limit and total_yielded < emit_limit and ext_idx < len(extents):
        cu_parts: list[tuple[int, int]] = []
        cu_collected = 0
        while cu_collected < cu_bytes and ext_idx < len(extents):
            off, length = extents[ext_idx]
            avail = length - ext_pos
            if avail <= 0:
                ext_idx += 1
                ext_pos = 0
                continue
            take = min(avail, cu_bytes - cu_collected)
            part_off = -1 if off < 0 else off + ext_pos
            cu_parts.append((part_off, take))
            cu_collected += take
            ext_pos += take
            if ext_pos >= length:
                ext_idx += 1
                ext_pos = 0

        if not cu_parts:
            break

        target_cu_out = min(cu_bytes, full_init_limit - cu_emitted)
        has_sparse = any(off < 0 for off, _ in cu_parts)
        has_alloc = any(off >= 0 for off, _ in cu_parts)

        if not has_alloc:
            # All-sparse compression unit: emit zeros in bounded chunks
            to_emit = min(target_cu_out, emit_limit - total_yielded)
            rem = to_emit
            while rem > 0:
                step = min(step_size, rem)
                yield b"\x00" * step
                rem -= step
            cu_emitted += target_cu_out
            total_yielded += to_emit
            continue

        if not has_sparse:
            # Uncompressed raw compression unit: stream directly from disk
            cu_read = 0
            for off, length in cu_parts:
                if cu_read >= target_cu_out or total_yielded >= emit_limit:
                    break
                part_need = min(length, target_cu_out - cu_read, emit_limit - total_yielded)
                pos = 0
                while pos < part_need:
                    step = min(step_size, part_need - pos)
                    chunk = read_fn(off + pos, step)
                    if not chunk:
                        return
                    yield chunk
                    got = len(chunk)
                    pos += got
                    cu_read += got
                    total_yielded += got
                    if got < step:
                        return
            cu_emitted += target_cu_out
            continue

        # Compressed unit (allocated leading clusters + trailing sparse clusters)
        decompressed = decode_compression_unit(
            read_fn, cu_parts, target_cu_out, chunk_size=step_size
        )
        if decompressed is None:
            return

        need = min(len(decompressed), emit_limit - total_yielded)
        for pos in range(0, need, step_size):
            yield decompressed[pos : pos + min(step_size, need - pos)]
        cu_emitted += len(decompressed)
        total_yielded += need

        if len(decompressed) < target_cu_out:
            return

    if cu_emitted >= full_init_limit and total_yielded < emit_limit:
        zero_rem = emit_limit - total_yielded
        while zero_rem > 0:
            step = min(step_size, zero_rem)
            yield b"\x00" * step
            zero_rem -= step
