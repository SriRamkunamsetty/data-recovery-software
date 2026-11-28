"""Safety tests proving modules outside PreviewSandbox never assign PREVIEW_VALIDATED."""

from __future__ import annotations

import ast
from pathlib import Path

_STRICT_NO_MENTION_DIRS = ("carving", "filesystems", "partitions")
_AST_CHECKED_DIRS = ("services", "presentation")
_ALLOWED_PREVIEW_MODULES = {
    "presentation/dialogs/preview_dialog.py",
}


def _is_preview_allowed_rel(rel_posix: str) -> bool:
    if rel_posix.startswith("presentation/preview/"):
        return True
    return rel_posix in _ALLOWED_PREVIEW_MODULES


def _is_read_only_ast_context(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> bool:
    """Return True only when PREVIEW_VALIDATED is used in a read/compare or dict-key lookup."""
    curr: ast.AST | None = node
    while curr is not None:
        parent = parents.get(curr)
        if parent is None:
            return False
        if isinstance(parent, ast.Compare):
            return True
        if isinstance(parent, ast.Dict) and curr in parent.keys:
            return True
        curr = parent
    return False


def scan_source_for_preview_validated(
    source_text: str, rel_posix: str, *, strict_no_mention: bool
) -> list[str]:
    """Scan Python source text for forbidden PREVIEW_VALIDATED assignments or mentions."""
    if "PREVIEW_VALIDATED" not in source_text:
        return []

    if strict_no_mention:
        return [f"{rel_posix}: references PREVIEW_VALIDATED outside PreviewSandbox"]

    tree = ast.parse(source_text, filename=rel_posix)
    parents: dict[ast.AST, ast.AST] = {}
    for parent_node in ast.walk(tree):
        for child in ast.iter_child_nodes(parent_node):
            parents[child] = parent_node

    violations: list[str] = []
    for node in ast.walk(tree):
        is_attr = isinstance(node, ast.Attribute) and node.attr == "PREVIEW_VALIDATED"
        is_name = isinstance(node, ast.Name) and node.id == "PREVIEW_VALIDATED"
        if (is_attr or is_name) and not _is_read_only_ast_context(node, parents):
            line = getattr(node, "lineno", 0)
            violations.append(
                f"{rel_posix}:{line}: sets or passes PREVIEW_VALIDATED outside PreviewSandbox"
            )
    return violations


def test_validators_and_parsers_never_emit_preview_validated() -> None:
    """CLAUDE.md Rule 7: Preview validated may only be set by real preview decoding."""
    src_root = Path(__file__).resolve().parents[2] / "src" / "recoverx"
    offenders: list[str] = []

    for dir_name in _STRICT_NO_MENTION_DIRS:
        directory = src_root / dir_name
        for py_file in sorted(directory.rglob("*.py")):
            rel_posix = py_file.relative_to(src_root).as_posix()
            offenders.extend(
                scan_source_for_preview_validated(
                    py_file.read_text(encoding="utf-8"),
                    rel_posix,
                    strict_no_mention=True,
                )
            )

    for dir_name in _AST_CHECKED_DIRS:
        directory = src_root / dir_name
        for py_file in sorted(directory.rglob("*.py")):
            rel_posix = py_file.relative_to(src_root).as_posix()
            if _is_preview_allowed_rel(rel_posix):
                continue
            offenders.extend(
                scan_source_for_preview_validated(
                    py_file.read_text(encoding="utf-8"),
                    rel_posix,
                    strict_no_mention=False,
                )
            )

    assert not offenders, (
        "Modules outside PreviewSandbox reference or assign PREVIEW_VALIDATED:\n"
        + "\n".join(offenders)
    )


def test_status_model_safety_scanner_rejects_bad_samples() -> None:
    """Acceptance check: AST scanner rejects assignments/calls while allowing comparisons."""
    assert scan_source_for_preview_validated(
        "status = CandidateStatus.PREVIEW_VALIDATED\n",
        "services/bad.py",
        strict_no_mention=False,
    )
    assert scan_source_for_preview_validated(
        "RecoveryCandidate(status=CandidateStatus.PREVIEW_VALIDATED)\n",
        "presentation/pages/bad_page.py",
        strict_no_mention=False,
    )
    assert scan_source_for_preview_validated(
        "def f():\n    return CandidateStatus.PREVIEW_VALIDATED\n",
        "services/bad_ret.py",
        strict_no_mention=False,
    )
    assert scan_source_for_preview_validated(
        "if CandidateStatus.PREVIEW_VALIDATED:\n    pass\n",
        "partitions/bad.py",
        strict_no_mention=True,
    )
    assert not scan_source_for_preview_validated(
        "ok = c.status in (\n"
        "    CandidateStatus.PREVIEW_VALIDATED,\n"
        "    CandidateStatus.STRUCTURE_VALIDATED,\n"
        ")\n",
        "services/report_service.py",
        strict_no_mention=False,
    )
    assert not scan_source_for_preview_validated(
        "_VIEW = {CandidateStatus.PREVIEW_VALIDATED: ('Preview validated', 'ok')}\n",
        "presentation/status_view.py",
        strict_no_mention=False,
    )
