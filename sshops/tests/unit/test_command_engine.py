"""命令规则引擎的单元测试：脱敏、ReDoS 启发式、规则匹配与日志写入。"""

from __future__ import annotations

from typing import Any

import pytest

from app.exceptions import InvalidArgumentException
from app.services import command_engine as engine

# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------


def test_sanitize_mysql_password_short_flag() -> None:
    assert engine.sanitize_command("mysql -u root -p hunter2 db") == "mysql -u root -p *** db"


def test_sanitize_long_password_flag() -> None:
    assert engine.sanitize_command("app --password=topsecret") == "app --password=***"


def test_sanitize_export_secrets() -> None:
    cmd = "export DB_PASSWORD=abc123 && export API_TOKEN=xyz"
    sanitized = engine.sanitize_command(cmd)
    assert "abc123" not in sanitized
    assert "xyz" not in sanitized
    assert sanitized.count("***") == 2


# ---------------------------------------------------------------------------
# ReDoS / 正则校验
# ---------------------------------------------------------------------------


def test_validate_regex_accepts_safe_pattern() -> None:
    engine.validate_regex_pattern(r"^rm\s+-rf\s+/$")
    engine.validate_regex_pattern(r"(ab*)c")


def test_validate_regex_rejects_invalid_pattern() -> None:
    with pytest.raises(InvalidArgumentException, match="格式无效"):
        engine.validate_regex_pattern("[invalid")


def test_validate_regex_rejects_too_long_pattern() -> None:
    with pytest.raises(InvalidArgumentException, match="过长"):
        engine.validate_regex_pattern("a" * (engine.REGEX_LEN_WARN_THRESHOLD + 1))


def test_validate_regex_rejects_nested_quantifier_bomb() -> None:
    with pytest.raises(InvalidArgumentException, match="ReDoS"):
        engine.validate_regex_pattern("(a+)+" + "x" * 130)
    with pytest.raises(InvalidArgumentException, match="ReDoS"):
        engine.validate_regex_pattern("(a|b)+" + "x" * 130)


def test_validate_regex_short_nested_quantifier_is_warn_only() -> None:
    # 短 pattern 不拒绝，但会记录 WARNING 供人工审核
    engine.validate_regex_pattern("(a+)+")


# ---------------------------------------------------------------------------
# 规则匹配
# ---------------------------------------------------------------------------


async def test_evaluate_command_returns_first_match(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = [
        {"id": 1, "name": "block-rm", "pattern": r"^rm\s+-rf", "action": "block"},
        {"id": 2, "name": "warn-rm", "pattern": r"^rm", "action": "warn"},
    ]

    async def fake_rules(scope: str) -> list[dict[str, Any]]:
        assert scope == "bulk"
        return rules

    monkeypatch.setattr(engine.rule_repo, "list_enabled_rules_for_scope", fake_rules)
    hit = await engine.evaluate_command("rm -rf /tmp/x", "bulk")
    assert hit is not None
    assert (hit.action, hit.rule_id, hit.rule_name) == ("block", 1, "block-rm")


async def test_evaluate_command_no_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    async def empty_rules(scope: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(engine.rule_repo, "list_enabled_rules_for_scope", empty_rules)
    assert await engine.evaluate_command("uptime", "bulk") is None


async def test_evaluate_command_skips_broken_pattern(monkeypatch: pytest.MonkeyPatch) -> None:
    async def rules(scope: str) -> list[dict[str, Any]]:
        return [
            {"id": 1, "name": "broken", "pattern": "([", "action": "block"},
            {"id": 2, "name": "warn", "pattern": r"^whoami", "action": "warn"},
        ]

    monkeypatch.setattr(engine.rule_repo, "list_enabled_rules_for_scope", rules)
    hit = await engine.evaluate_command("whoami", "bulk")
    assert hit is not None
    assert hit.rule_id == 2


# ---------------------------------------------------------------------------
# 处置 + 日志
# ---------------------------------------------------------------------------


async def _run_check(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rules: list[dict[str, Any]],
    command: str = "some command",
    confirmed: bool = False,
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def fake_rules(scope: str) -> list[dict[str, Any]]:
        return rules

    async def fake_insert(**kwargs: Any) -> int:
        captured.update(kwargs)
        return 1

    monkeypatch.setattr(engine.rule_repo, "list_enabled_rules_for_scope", fake_rules)
    monkeypatch.setattr(engine.log_repo, "insert_command_log", fake_insert)

    await engine.check_and_log_command(
        command=command,
        scope="bulk",
        channel="ssh",
        user_id=1,
        asset_id=1,
        confirmed=confirmed,
    )
    return captured


async def test_block_rule_logs_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_check(
        monkeypatch,
        rules=[{"id": 5, "name": "block", "pattern": r"^danger", "action": "block"}],
        command="danger --password=secret",
    )
    assert captured["result_status"] == "blocked"
    assert captured["risk_action"] == "block"
    assert captured["risk_rule_id"] == 5
    assert "secret" not in captured["command"]


async def test_confirm_rule_requires_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_check(
        monkeypatch,
        rules=[{"id": 6, "name": "confirm", "pattern": r"^reboot", "action": "confirm"}],
        command="reboot",
        confirmed=False,
    )
    assert captured["result_status"] == "blocked"
    assert captured["risk_action"] == "confirm"


async def test_confirm_rule_confirmed_is_success(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_check(
        monkeypatch,
        rules=[{"id": 6, "name": "confirm", "pattern": r"^reboot", "action": "confirm"}],
        command="reboot",
        confirmed=True,
    )
    assert captured["result_status"] == "success"


async def test_warn_rule_is_success(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_check(
        monkeypatch,
        rules=[{"id": 7, "name": "warn", "pattern": r"^ls", "action": "warn"}],
        command="ls -la",
    )
    assert captured["result_status"] == "success"
    assert captured["risk_action"] == "warn"


async def test_no_rule_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_check(monkeypatch, rules=[], command="uptime")
    assert captured["result_status"] == "success"
    assert captured["risk_action"] == "none"
    assert captured["risk_rule_id"] is None
