"""Pytest configuration and global fixtures."""

import os

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Configure test environment for headless Qt UI testing."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip tests marked windows_only when running on non-Windows platforms."""
    if os.name == "nt":
        return
    skip_win = pytest.mark.skip(reason="Requires Windows platform APIs / path semantics")
    for item in items:
        if "windows_only" in item.keywords:
            item.add_marker(skip_win)


@pytest.fixture
def sample_sha256() -> str:
    """A valid 64-character lowercase SHA-256 string for tests."""
    return "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


@pytest.fixture(scope="session", autouse=True)
def _qt_orderly_shutdown() -> object:
    """Tear Qt objects down before the interpreter exits.

    Without this, widgets and worker threads left over from UI tests can be destroyed after the
    QApplication, which intermittently crashes the interpreter at exit (exit code 139).
    """
    yield
    try:
        import gc

        from PySide6.QtCore import QThreadPool
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return
    QThreadPool.globalInstance().waitForDone(5000)
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    for widget in app.topLevelWidgets():
        widget.close()
        widget.deleteLater()
    app.processEvents()
    gc.collect()
    app.processEvents()
