"""作业可观测性与启动自检的单元测试（不依赖数据库）。

覆盖：
1. 错误分类映射（不可达 vs 认证 / host key / 规则 / 执行 / 内部）；
2. 主密钥启动自检的故障注入（解密失败 → 降级，不崩溃）；
3. /health/ready 降级原因读取；
4. Idempotency-Key 规范化与长度校验。
"""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("connection_error:OSError", "unreachable"),
        ("connection_error:TimeoutError", "unreachable"),
        ("timeout", "unreachable"),
        ("auth_failed", "auth"),
        ("host_key_mismatch", "host_key"),
        ("rule_blocked:no-rm", "rule"),
        ("rule_confirm_not_confirmed:rm", "rule"),
        ("command_exit_code_7", "execution"),
        ("internal_error:RuntimeError", "internal"),
        ("unexpected_error:ValueError", "internal"),
        ("credential_retrieval_failed", "credential"),
        ("no_credential_configured", "credential"),
        ("something_unknown", "other"),
        (None, None),
        ("", None),
    ],
)
def test_classify_target_error(reason: str | None, expected: str | None) -> None:
    from app.services.bulk_executor import _classify_target_error

    assert _classify_target_error(reason) == expected


# ---------------------------------------------------------------------------
# MASTER_KEY 启动自检
# ---------------------------------------------------------------------------


class _FakeCredentialRow(dict):
    """模拟 asyncpg Record 的最小只读行为。"""


async def test_master_key_selfcheck_passes_when_decrypt_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import credential_management

    async def fake_row() -> _FakeCredentialRow:
        return _FakeCredentialRow(id=1, encrypted_data=b"ct", nonce=b"n" * 12, key_version=1)

    monkeypatch.setattr(credential_management.cred_repo, "get_first_credential_for_key_check", fake_row)

    from app.services import credential_service

    monkeypatch.setattr(credential_service, "unpack_credential", lambda *a, **k: {"username": "u"})

    ok, reason = await credential_management.verify_master_key_decryptability()
    assert ok is True
    assert reason is None


async def test_master_key_selfcheck_degrades_on_decrypt_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """解密失败必须返回降级原因，且不抛出（不阻断启动）。"""
    from app.exceptions import EncryptionException
    from app.services import credential_management, credential_service

    async def fake_row() -> _FakeCredentialRow:
        return _FakeCredentialRow(id=7, encrypted_data=b"ct", nonce=b"n" * 12, key_version=1)

    def boom(*args: object, **kwargs: object) -> dict[str, str]:
        raise EncryptionException("凭证解密失败（完整性校验未通过）")

    monkeypatch.setattr(credential_management.cred_repo, "get_first_credential_for_key_check", fake_row)
    monkeypatch.setattr(credential_service, "unpack_credential", boom)

    ok, reason = await credential_management.verify_master_key_decryptability()
    assert ok is False
    assert reason == "master_key_decryption_failed"


async def test_master_key_selfcheck_skips_when_no_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import credential_management

    async def no_row() -> None:
        return None

    monkeypatch.setattr(credential_management.cred_repo, "get_first_credential_for_key_check", no_row)

    ok, reason = await credential_management.verify_master_key_decryptability()
    assert ok is True
    assert reason is None


async def test_master_key_selfcheck_skips_on_db_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据库瞬时不可用不能被误判为主密钥损坏（DB 就绪由 readiness 独立检查）。"""
    from app.services import credential_management

    async def db_down() -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(credential_management.cred_repo, "get_first_credential_for_key_check", db_down)

    ok, reason = await credential_management.verify_master_key_decryptability()
    assert ok is True
    assert reason is None


def test_readiness_reports_master_key_failure() -> None:
    import app.main as main_module

    main_module._readiness_state.clear()
    try:
        assert main_module._master_key_readiness_failure() is None

        main_module._readiness_state["credential_key_check"] = "ok"
        assert main_module._master_key_readiness_failure() is None

        main_module._readiness_state["credential_key_check"] = "failed"
        main_module._readiness_state["credential_key_failure"] = "master_key_decryption_failed"
        assert main_module._master_key_readiness_failure() == "master_key_decryption_failed"

        # 失败但没有原因码时仍应给出稳定默认值
        main_module._readiness_state.pop("credential_key_failure")
        assert main_module._master_key_readiness_failure() == "master_key_decryption_failed"
    finally:
        main_module._readiness_state.clear()


# ---------------------------------------------------------------------------
# Idempotency-Key 规范化
# ---------------------------------------------------------------------------


def test_idempotency_key_normalization() -> None:
    from app.api.routes.bulk import _normalize_idempotency_key

    assert _normalize_idempotency_key(None) is None
    assert _normalize_idempotency_key("   ") is None
    assert _normalize_idempotency_key("  req-123  ") == "req-123"
    assert _normalize_idempotency_key("x" * 255) == "x" * 255


def test_idempotency_key_too_long_rejected() -> None:
    from app.api.routes.bulk import _normalize_idempotency_key
    from app.exceptions import InvalidArgumentException

    with pytest.raises(InvalidArgumentException):
        _normalize_idempotency_key("x" * 256)
