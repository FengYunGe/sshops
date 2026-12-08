"""测试全局环境：固定必需的配置环境变量，隔离全局 settings 缓存。"""

from __future__ import annotations

import base64
import os
import secrets

import pytest

os.environ.setdefault("POSTGRES_DSN", "postgresql://placeholder:placeholder@localhost:5432/sshops")
os.environ.setdefault("JWT_SECRET", secrets.token_urlsafe(48))
os.environ.setdefault("MASTER_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
os.environ.setdefault("APP_ROLE", "all")


@pytest.fixture(autouse=True)
def _reset_settings() -> None:
    """每个测试前后清空 settings 单例，避免测试间互相污染。"""
    from app.config import reset_settings_for_testing

    reset_settings_for_testing()
    yield
    reset_settings_for_testing()
