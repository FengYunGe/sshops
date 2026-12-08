"""命令脱敏单元测试（第九轮加固）。"""

from __future__ import annotations

import pytest

from app.services.redaction import mask_command_secrets

_LONG_FLAGS = [
    "--password",
    "--passwd",
    "--pass",
    "--pwd",
    "--token",
    "--access-token",
    "--session-token",
    "--secret",
    "--secret-key",
    "--api-key",
    "--api_key",
    "--apikey",
    "--key",
    "--auth",
    "--credential",
    "--creds",
    "--bearer",
    "--private-key",
    "--private_key",
    "--identity",
    "--cert",
    "--certificate",
    "--vault",
    "--user",
    "--username",
]

_KV_KEYS = [
    "password",
    "passwd",
    "pass",
    "pwd",
    "token",
    "access_token",
    "private_key",
    "secret_key",
]


@pytest.mark.parametrize("flag", _LONG_FLAGS)
def test_long_flags_masked(flag: str) -> None:
    assert mask_command_secrets(f"tool {flag} SECRETVALUE") == f"tool {flag} ***"


@pytest.mark.parametrize("flag", ["-p", "-u", "-i"])
def test_short_flags_masked(flag: str) -> None:
    assert mask_command_secrets(f"tool {flag} SECRETVALUE") == f"tool {flag} ***"


def test_short_port_kept() -> None:
    assert mask_command_secrets("ssh -p 2222 host") == "ssh -p 2222 host"
    assert mask_command_secrets("mysql -h db -p 3306 -u root") == "mysql -h db -p 3306 -u ***"


def test_attached_short_flag() -> None:
    assert mask_command_secrets("mysql -pS3cret") == "mysql -p***"
    assert mask_command_secrets("mysql -p3306") == "mysql -p3306"


@pytest.mark.parametrize("key", _KV_KEYS)
def test_key_value_masked(key: str) -> None:
    assert mask_command_secrets(f"echo {key}=SECRETVALUE") == f"echo {key}=***"


def test_json_style_masked() -> None:
    assert mask_command_secrets('{"password":"SECRETVALUE"}') == '{"password":"***"}'


def test_quoted_value_masked() -> None:
    assert mask_command_secrets("tool --password 'S3cret value'") == "tool --password '***'"
    assert mask_command_secrets('tool --token="a b"') == 'tool --token="***"'


def test_high_entropy_token_masked() -> None:
    assert mask_command_secrets("aws AKIAIOSFODNN7EXAMPLE") == "aws ***"
    assert mask_command_secrets("echo SECRETVAL_1796517281") == "echo ***"
    assert mask_command_secrets("echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa") == "echo ***"
    # 短裸 token：全大写非常见词一律掩码
    assert mask_command_secrets("echo SECRET") == "echo ***"


def test_benign_commands_unchanged() -> None:
    assert mask_command_secrets("echo hello") == "echo hello"
    assert mask_command_secrets("ls -la /var/log") == "ls -la /var/log"
    assert mask_command_secrets("ssh user@db.prod.internal") == "ssh user@db.prod.internal"
    assert mask_command_secrets("SELECT * FROM users WHERE id = 1") == "SELECT * FROM users WHERE id = 1"
    assert mask_command_secrets("echo ERROR") == "echo ERROR"
    assert mask_command_secrets("") == ""
    assert mask_command_secrets(None) is None
