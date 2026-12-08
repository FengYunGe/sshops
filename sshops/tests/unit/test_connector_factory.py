"""ConnectorFactory 协议选择与降级规则的单元测试（不建立真实连接）。"""

from __future__ import annotations

from typing import Any

import pytest

from app.connectors import factory
from app.connectors.base import ConnectionError, HostKeyMismatchError


def _patch_try_protocol(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    async def fake_try(protocol: str, params: Any) -> Any:
        calls.append(protocol)
        if protocol == "ssh":
            raise ConnectionError("ssh down")
        return object()

    monkeypatch.setattr(factory, "_try_protocol", fake_try)
    return calls


async def test_no_downgrade_when_asset_disallows_telnet(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_try_protocol(monkeypatch)
    with pytest.raises(ConnectionError, match="All connection attempts failed"):
        await factory.build_connector(
            host="10.0.0.1",
            port=22,
            username="root",
            password="x",
            prefer_protocol="ssh",
            allow_telnet_fallback=True,
            allow_telnet_flag=False,
        )
    # 资产级 allow_telnet=False 是最后一道防线，绝不尝试 telnet
    assert calls == ["ssh"]


async def test_downgrade_to_telnet_when_explicitly_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_try_protocol(monkeypatch)
    connector = await factory.build_connector(
        host="10.0.0.1",
        port=22,
        username="root",
        password="x",
        prefer_protocol="ssh",
        allow_telnet_fallback=True,
        allow_telnet_flag=True,
    )
    assert connector is not None
    assert calls == ["ssh", "telnet"]


async def test_no_downgrade_on_host_key_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """host key 校验失败属于安全失败，即使用户允许 Telnet 也不能降级。"""
    calls: list[str] = []

    async def fake_try(protocol: str, params: Any) -> Any:
        calls.append(protocol)
        raise HostKeyMismatchError("host key mismatch")

    monkeypatch.setattr(factory, "_try_protocol", fake_try)

    with pytest.raises(ConnectionError, match="All connection attempts failed"):
        await factory.build_connector(
            host="10.0.0.1",
            port=22,
            username="root",
            password="x",
            prefer_protocol="ssh",
            allow_telnet_fallback=True,
            allow_telnet_flag=True,
        )
    assert calls == ["ssh"]


async def test_prefer_telnet_without_asset_flag_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_try_protocol(monkeypatch)
    with pytest.raises(ConnectionError, match="All connection attempts failed"):
        await factory.build_connector(
            host="10.0.0.1",
            port=23,
            username="root",
            password="x",
            prefer_protocol="telnet",
            allow_telnet_fallback=False,
            allow_telnet_flag=False,
        )
    assert calls == []


async def test_build_connector_for_asset_requires_host() -> None:
    with pytest.raises(ConnectionError, match="no host or ip"):
        await factory.build_connector_for_asset(
            {"id": 3, "hostname": None, "ip": None, "port": 22},
            {"username": "root", "password": "x"},
        )
