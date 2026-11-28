"""Unit tests for configuration validation."""

import pytest

from recoverx.config import AppConfig, CollisionPolicy


def test_default_config_valid() -> None:
    config = AppConfig()
    assert config.scan_chunk_size_bytes == 1024 * 1024
    assert config.scan_overlap_bytes == 64 * 1024
    assert config.max_preview_file_size_bytes == 10 * 1024 * 1024
    assert config.preview_timeout_seconds == 5.0
    assert config.collision_policy == CollisionPolicy.RENAME


def test_invalid_chunk_size_rejected() -> None:
    with pytest.raises(ValueError, match="scan_chunk_size_bytes must be positive"):
        AppConfig(scan_chunk_size_bytes=0)


def test_negative_overlap_rejected() -> None:
    with pytest.raises(ValueError, match="scan_overlap_bytes must be non-negative"):
        AppConfig(scan_overlap_bytes=-1)


def test_overlap_greater_than_chunk_rejected() -> None:
    with pytest.raises(ValueError, match="scan_overlap_bytes must be smaller"):
        AppConfig(scan_chunk_size_bytes=1000, scan_overlap_bytes=1000)


@pytest.mark.parametrize("bad_size", [0, -1, -1024])
def test_non_positive_preview_file_size_rejected(bad_size: int) -> None:
    with pytest.raises(ValueError, match="max_preview_file_size_bytes must be positive"):
        AppConfig(max_preview_file_size_bytes=bad_size)


@pytest.mark.parametrize("bad_timeout", [0.0, -0.5, -5.0])
def test_non_positive_preview_timeout_rejected(bad_timeout: float) -> None:
    with pytest.raises(ValueError, match="preview_timeout_seconds must be positive"):
        AppConfig(preview_timeout_seconds=bad_timeout)
