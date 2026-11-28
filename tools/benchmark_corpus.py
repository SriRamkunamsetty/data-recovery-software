"""M26 Accuracy & false-positive evaluation across carving format validators."""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from recoverx.carving.registry import SignatureRegistry  # noqa: E402
from recoverx.domain.device import DeviceIdentity, StorageDevice  # noqa: E402
from recoverx.domain.enums import CandidateStatus, DeviceTriageStatus  # noqa: E402
from recoverx.infrastructure.storage.base import ReadOnlyBlockDevice  # noqa: E402


class _MemDev(ReadOnlyBlockDevice):
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._closed = False
        ident = DeviceIdentity("Bench", "Mem", "0", len(data), 512, 512, "bench", "")
        self._info = StorageDevice(ident, "Image", None, (), None, True, DeviceTriageStatus.UNKNOWN)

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
        return 512

    @property
    def is_closed(self) -> bool:
        return self._closed

    def read_at(self, offset: int, length: int) -> bytes:
        self.validate_bounds(offset, length)
        return self._data[offset : offset + length]

    def close(self) -> None:
        self._closed = True


def evaluate_corpus(corpus_dir: Path) -> dict[str, object]:
    """Evaluate precision against real seed files and false-positive resistance against noise."""
    reg = SignatureRegistry.default_registry()
    valid_hits = 0
    valid_total = 0
    details: list[dict[str, object]] = []

    for seed in sorted(corpus_dir.glob("sample_*.bin")):
        ext = seed.stem.replace("sample_", "")
        validator = reg.get_validator_for_extension(ext)
        if validator is None:
            continue
        valid_total += 1
        data = seed.read_bytes()
        dev = _MemDev(data)
        res = validator.validate(dev, 0, max_search_bytes=max(len(data), 4096))
        ok = res.status == CandidateStatus.STRUCTURE_VALIDATED and res.size_bytes == len(data)
        if ok:
            valid_hits += 1
        details.append(
            {
                "seed": seed.name,
                "status": res.status.value,
                "size_bytes": res.size_bytes,
                "expected_bytes": len(data),
                "exact_match": ok,
            }
        )

    # Check false-positive structural validation rate on high-entropy noise with magic prefixes
    rng = random.Random(42)
    noise_false_positives = 0
    noise_trials = 0
    for sig in reg.signatures:
        noise_trials += 1
        blob = bytearray(rng.randbytes(4096))
        end_off = sig.magic_offset + len(sig.magic)
        blob[sig.magic_offset : end_off] = sig.magic
        res = sig.validator.validate(_MemDev(bytes(blob)), 0, max_search_bytes=4096)
        if res.status == CandidateStatus.STRUCTURE_VALIDATED:
            noise_false_positives += 1

    return {
        "valid_exact_matches": valid_hits,
        "valid_total": valid_total,
        "noise_trials": noise_trials,
        "noise_false_validated": noise_false_positives,
        "details": details,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate RecoverX validator corpus accuracy")
    parser.add_argument(
        "--corpus",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "tests" / "fuzz" / "corpus",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    out = evaluate_corpus(args.corpus)
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(
            f"Corpus exact structure matches: {out['valid_exact_matches']}/{out['valid_total']} | "
            f"Random-noise false validated: {out['noise_false_validated']}/{out['noise_trials']}"
        )
    return 0 if os.path.exists(args.corpus) else 1


if __name__ == "__main__":
    raise SystemExit(main())
