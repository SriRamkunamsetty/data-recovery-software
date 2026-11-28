# Contributing to RecoverX

Thank you for helping improve RecoverX. Because data recovery software handles potentially irreplaceable user media, **every contribution must uphold all safety rules in [CLAUDE.md](CLAUDE.md)**.

## Non-Negotiable Safety Rules

1. **Zero Source Writes:** Any code touching physical disks or disk images must open them strictly read-only (`ReadOnlyBlockDevice`). Windows device access may use only the approved calls and IOCTLs documented in [docs/WIN32_ALLOWLIST.md](docs/WIN32_ALLOWLIST.md).
2. **Honest Statuses & Capabilities:** Use only the exact statuses defined in [docs/STATUSES.md](docs/STATUSES.md) and capability classifications in [docs/CAPABILITIES.md](docs/CAPABILITIES.md). Never guess missing values or report a carving hit as decoded unless `PreviewSandbox` decoded it cleanly.
3. **Adversarial Input Resilience:** Untrusted bytes from damaged media (boot sectors, FAT chains, MFT runs, JPEG/PNG/PDF/ZIP headers) must respect the bounds configured in `AppConfig`.

## Development Checks

Run all checks locally before opening a pull request:

```powershell
ruff format --check src tests scripts tools
ruff check src tests scripts tools
mypy src tests tools
pytest
```

## Adding a New Carving Format Validator

1. Create a module under `src/recoverx/carving/validators/<format>.py` subclassing `FormatValidator`:
   - Implement `format_name`, `default_extension`, `magic_bytes`, and `validate(device, header_offset, max_search_bytes) -> ValidationResult`.
   - Use `CandidateStatus.STRUCTURE_VALIDATED` **only** when walking the complete internal container/marker chain reaches a valid structural trailer/EOF. Return `CandidateStatus.TRUNCATED` when data stops early and `CandidateStatus.SIGNATURE_MATCHED` when structure cannot be walked cleanly.
2. Register the signature and validator in `SignatureRegistry.default_registry()` (`src/recoverx/carving/registry.py`).
3. Update `docs/CAPABILITIES.md` honestly once real tests and fuzzing cover the new validator.
4. Add unit tests under `tests/unit/`, a seed payload in `tests/fuzz/corpus/`, and verify `tests/safety/` and `tests/fuzz/` remain green.
