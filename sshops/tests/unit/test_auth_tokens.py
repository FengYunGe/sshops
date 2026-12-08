"""密码哈希与 JWT 令牌的单元测试（不依赖数据库）。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.exceptions import AuthException
from app.services import auth


def test_password_hash_roundtrip() -> None:
    hashed = auth.hash_password("CorrectHorseBattery")
    assert hashed != "CorrectHorseBattery"
    assert hashed.startswith("$argon2id$")
    assert auth.verify_password("CorrectHorseBattery", hashed) is True
    assert auth.verify_password("wrong-password", hashed) is False


def test_verify_password_tolerates_invalid_hash() -> None:
    assert auth.verify_password("x", "not-a-valid-hash") is False


def test_access_token_roundtrip() -> None:
    token, expire_at = auth._issue_access_token(7, "alice", ["ops"])
    claims = auth.decode_access_token(token)
    assert claims["sub"] == "7"
    assert claims["username"] == "alice"
    assert claims["roles"] == ["ops"]
    assert claims["ver"] == 0
    assert expire_at > datetime.now(UTC)


def test_access_token_carries_token_version() -> None:
    token, _ = auth._issue_access_token(7, "alice", ["ops"], 3)
    assert auth.decode_access_token(token)["ver"] == 3


def test_expired_token_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = auth.get_settings()
    monkeypatch.setattr(auth, "get_settings", lambda: replace(settings, jwt_access_expire_minutes=-1))
    token, _ = auth._issue_access_token(1, "bob", [])
    with pytest.raises(AuthException) as exc:
        auth.decode_access_token(token)
    assert exc.value.error_code == "AUTH_TOKEN_EXPIRED"


async def test_unknown_user_still_runs_password_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    """用户不存在时也必须执行一次 Argon2 校验，避免登录耗时差异泄露用户名。"""

    async def _missing(username: str) -> None:
        return None

    calls: list[str] = []

    def _record_and_fail(password: str, password_hash: str) -> bool:
        calls.append(password_hash)
        return False

    monkeypatch.setattr(auth.users_repo, "get_user_by_username", _missing)
    monkeypatch.setattr(auth, "verify_password", _record_and_fail)

    # 用户不存在也会写审计日志（进一步压缩时序差异），mock 掉避免依赖 DB
    async def _fake_audit(**_: object) -> None:
        return None

    monkeypatch.setattr(auth.audit_repo, "log_event", _fake_audit)

    with pytest.raises(AuthException) as exc:
        await auth.login("does-not-exist", "whatever")
    assert exc.value.error_code == "AUTH_INVALID_CREDENTIALS"
    assert len(calls) == 1


def test_invalid_signature_rejected() -> None:
    settings = auth.get_settings()
    now = datetime.now(UTC)
    forged = jwt.encode(
        {
            "sub": 1,
            "username": "mallory",
            "roles": [],
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        "wrong-secret-value-0123456789abcdef",
        algorithm="HS256",
    )
    with pytest.raises(AuthException):
        auth.decode_access_token(forged)
    assert settings.jwt_secret != "wrong-secret-value-0123456789abcdef"
