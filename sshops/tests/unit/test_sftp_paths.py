"""SFTP 远程路径规范化的单元测试（防路径穿越）。"""

from __future__ import annotations

import pytest

from app.exceptions import InvalidArgumentException
from app.services.sftp_service import normalize_remote_path


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/", "/"),
        ("/var/log", "/var/log"),
        ("/var/log/", "/var/log"),
        ("/var///log", "/var/log"),
        ("/home/ops/./file.txt", "/home/ops/file.txt"),
    ],
)
def test_normalize_accepts_absolute_paths(raw: str, expected: str) -> None:
    assert normalize_remote_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "relative/path",
        "../etc/passwd",
        "/var/../etc/passwd",
        "/tmp/\x00evil",
    ],
)
def test_normalize_rejects_unsafe_paths(raw: str) -> None:
    with pytest.raises(InvalidArgumentException):
        normalize_remote_path(raw)
