"""配置加载与校验的单元测试（不依赖数据库）。"""

from __future__ import annotations

import base64

import pytest

from app.config import (
    AppRole,
    load_settings,
    looks_like_postgres_dsn,
)


def test_load_settings_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    monkeypatch.setenv("APP_ROLE", "all")
    settings = load_settings()
    assert settings.postgres_dsn.startswith("postgresql://")
    assert settings.app_role == AppRole.ALL
    assert len(settings.master_key) == 32
    assert settings.cors_origins == ()
    assert settings.enable_api_docs is False
    assert settings.login_rate_limit_per_ip_per_minute == 5


def test_missing_postgres_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    with pytest.raises(ValueError, match="POSTGRES_DSN is required"):
        load_settings()


def test_invalid_postgres_dsn_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_DSN", "sqlite:///tmp/test.db")
    with pytest.raises(ValueError, match="postgresql://"):
        load_settings()


def test_short_jwt_secret_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", "too-short")
    with pytest.raises(ValueError, match="JWT_SECRET"):
        load_settings()


def test_master_key_wrong_length(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MASTER_KEY", base64.b64encode(b"only-16-bytes-key").decode())
    with pytest.raises(ValueError, match="exactly 32 bytes"):
        load_settings()


def test_master_key_not_base64(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MASTER_KEY", "!!!not-base64!!!")
    with pytest.raises(ValueError, match="Base64"):
        load_settings()


def test_invalid_app_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ROLE", "unknown")
    with pytest.raises(ValueError, match="APP_ROLE"):
        load_settings()


def test_boolean_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELNET_ALLOWED_GLOBALLY", "yes")
    assert load_settings().telnet_allowed_globally is True

    monkeypatch.setenv("TELNET_ALLOWED_GLOBALLY", "off")
    assert load_settings().telnet_allowed_globally is False

    monkeypatch.setenv("TELNET_ALLOWED_GLOBALLY", "maybe")
    with pytest.raises(ValueError, match="boolean"):
        load_settings()


def test_cors_origins_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example.com, https://b.example.com")
    assert load_settings().cors_origins == ("https://a.example.com", "https://b.example.com")


def test_invalid_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")
    with pytest.raises(ValueError, match="LOG_LEVEL"):
        load_settings()


def test_looks_like_postgres_dsn() -> None:
    assert looks_like_postgres_dsn("postgresql://u:p@localhost:5432/db")
    assert looks_like_postgres_dsn("postgres://u@localhost/db")
    assert not looks_like_postgres_dsn("mysql://u@localhost/db")
    assert not looks_like_postgres_dsn("postgresql://")


def test_invalid_pool_range_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """连接池下限大于上限会让 create_pool 运行期才失败，必须在启动时拒绝。"""
    monkeypatch.setenv("DB_POOL_MIN", "10")
    monkeypatch.setenv("DB_POOL_MAX", "2")
    with pytest.raises(ValueError, match="DB_POOL_MAX"):
        load_settings()


def test_non_positive_resource_limits_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """并发/超时/上限为 0 或负数会导致资源保护失效或忙轮询。"""
    monkeypatch.setenv("BULK_MAX_CONCURRENCY", "0")
    with pytest.raises(ValueError, match="BULK_MAX_CONCURRENCY"):
        load_settings()

    monkeypatch.delenv("BULK_MAX_CONCURRENCY", raising=False)
    monkeypatch.setenv("SSH_COMMAND_TIMEOUT", "0")
    with pytest.raises(ValueError, match="SSH_COMMAND_TIMEOUT"):
        load_settings()

    monkeypatch.delenv("SSH_COMMAND_TIMEOUT", raising=False)
    monkeypatch.setenv("HTTP_BODY_READ_TIMEOUT_SECONDS", "-1")
    with pytest.raises(ValueError, match="HTTP_BODY_READ_TIMEOUT_SECONDS"):
        load_settings()
