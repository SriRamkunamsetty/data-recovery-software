## Summary

Explain the goal and scope of this PR.

## Safety & Verification Checklist

- [ ] No source disk/image write primitives or unallowlisted Win32 IOCTLs introduced (`tests/safety/` passes)
- [ ] Candidate statuses and capabilities remain strictly factual ([docs/STATUSES.md](docs/STATUSES.md), [docs/CAPABILITIES.md](docs/CAPABILITIES.md))
- [ ] `ruff format --check`, `ruff check`, `mypy src tests`, and `pytest` pass cleanly
- [ ] New format parsers/validators include unit tests and fuzz coverage under `tests/fuzz/`
