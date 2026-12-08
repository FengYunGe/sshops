"""ConnectorFactory —— 根据资产协议/凭据自动选连接器 + 协议降级。

调用约定：
    connector = await build_connector_for_asset(asset_row, credential_plaintext, *, prefer="ssh")
    async with connector as conn:
        result = await conn.exec("whoami")

协议降级规则（严格）：
1. 先尝试资产推荐的首选协议（asset.protocol_pref 或默认 "ssh"）
2. 如果 SSH 失败且 asset.allow_telnet=True，**且** service 层显式开启降级，才 fallback 到 Telnet
3. 全部失败时抛 ConnectionError，带各协议的错误明细
4. allow_telnet=False 的资产，Telnet 永远不尝试
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any

from .base import (
    AuthenticationError,
    BaseConnector,
    ConnectionError,
    ConnectionParams,
    HostKeyMismatchError,
)
from .ssh import SSHConnector
from .telnet import TelnetConnector

logger = logging.getLogger("sshops.connectors.factory")


def build_pool_key(
    *,
    username: str,
    host: str,
    port: int,
    password: str | None,
    private_key: str | None,
    host_key: str | None,
) -> str:
    """构造 SSH 连接池键。

    键必须包含凭据指纹与 host_key 约束：同主机同用户名但凭据不同的两个资产
    不允许复用同一条连接（认证串用），host_key 指纹校验也可能被绕过。
    凭据只存 SHA-256 前 12 位指纹，明文不进入日志。
    """
    target_key = f"{username}@{host}:{port}"
    cred_material = password or private_key or ""
    cred_sig = hashlib.sha256(cred_material.encode("utf-8", "replace")).hexdigest()[:12]
    # None（严格 known_hosts 校验）、""（跳过校验的测试模式）、指纹串三者安全语义不同，
    # 池键必须区分，否则一种约束的连接可能被另一种约束的资产复用
    if host_key is None:
        hk_material = "strict-known-hosts"
    elif host_key == "":
        hk_material = "skip-verification"
    else:
        hk_material = host_key
    hk_sig = hashlib.sha256(hk_material.encode("utf-8", "replace")).hexdigest()[:12]
    return f"{target_key}#{cred_sig}#{hk_sig}"


async def _try_protocol(
    protocol: str,
    params: ConnectionParams,
) -> BaseConnector:
    """尝试单个协议连接。失败抛异常，由调用方决定是否 fallback。"""
    if protocol == "ssh":
        connector: BaseConnector = SSHConnector(params)
    elif protocol == "telnet":
        connector = TelnetConnector(params)
    else:
        raise ConnectionError(f"Unknown protocol: {protocol}")

    await connector.connect()
    return connector


async def build_connector(
    *,
    host: str,
    port: int,
    username: str,
    password: str | None = None,
    private_key: str | None = None,
    passphrase: str | None = None,
    asset_id: int | None = None,
    host_key: str | None = None,
    timeout: float = 10.0,
    prefer_protocol: str = "ssh",
    allow_telnet_fallback: bool = False,
    allow_telnet_flag: bool = False,
) -> BaseConnector:
    """构建并建立连接的工厂函数。

    Args:
        host: 目标主机
        port: 目标端口
        username: 认证用户名
        password / private_key / passphrase: 凭据（二选一或都有）
        asset_id: 资产 ID（用于日志）
        host_key: SSH host key 指纹，None 走系统 known_hosts，空字符串跳过校验（测试）
        timeout: 连接超时秒数
        prefer_protocol: "ssh" 或 "telnet"，首选协议
        allow_telnet_fallback: 当首选失败时，是否允许 fallback 到另一种协议
        allow_telnet_flag: **资产级别** 是否允许 Telnet。如果为 False，即使 allow_telnet_fallback=True 也不会尝试 Telnet。
                          这是最后一道防线，不得绕过。

    Returns:
        已连接的 connector（async with 可用）

    Raises:
        ConnectionError: 所有尝试都失败
    """
    target_key = f"{username}@{host}:{port}"
    params = ConnectionParams(
        host=host,
        port=port,
        username=username,
        password=password,
        private_key=private_key,
        passphrase=passphrase,
        timeout=timeout,
        host_key=host_key,
        allow_telnet=allow_telnet_flag,
        asset_id=asset_id,
        key=build_pool_key(
            username=username,
            host=host,
            port=port,
            password=password,
            private_key=private_key,
            host_key=host_key,
        ),
    )

    errors: list[tuple[str, str]] = []
    # 安全类失败（host key / 认证）绝不降级到明文 Telnet
    security_failure = False

    # --- 首选 ---
    try:
        logger.info("ConnectorFactory: attempting %s for %s", prefer_protocol, target_key)
        if prefer_protocol == "telnet" and not allow_telnet_flag:
            # 防御：Telnet 必须有显式 allow_telnet
            errors.append(("telnet", "Telnet not allowed for this asset"))
        else:
            connector = await _try_protocol(prefer_protocol, params)
            return connector
    # 注意：AuthenticationError / HostKeyMismatchError 都是 ConnectionError 的子类，
    # 必须先捕获，否则会被通用分支吞掉而错误地触发 Telnet 降级。
    except AuthenticationError as exc:
        errors.append((prefer_protocol, str(exc)))
        security_failure = True
        logger.warning("ConnectorFactory: %s auth failed for %s: %s", prefer_protocol, target_key, exc)
    except HostKeyMismatchError as exc:
        errors.append((prefer_protocol, str(exc)))
        security_failure = True
        logger.warning("ConnectorFactory: %s host key mismatch for %s: %s", prefer_protocol, target_key, exc)
    except ConnectionError as exc:
        errors.append((prefer_protocol, str(exc)))
        logger.warning("ConnectorFactory: %s failed for %s: %s", prefer_protocol, target_key, exc)

    # --- 协议降级（安全失败不降级）---
    if allow_telnet_fallback and prefer_protocol == "ssh" and allow_telnet_flag and not security_failure:
        try:
            logger.info("ConnectorFactory: falling back to TELNET for %s (SSH failed)", target_key)
            connector = await _try_protocol("telnet", params)
            logger.warning(
                "ConnectorFactory: protocol DOWNGRADED to TELNET for %s — PLAINTEXT risk!",
                target_key,
            )
            return connector
        except Exception as exc:
            errors.append(("telnet", str(exc)))

    if allow_telnet_fallback and prefer_protocol == "telnet":
        # Telnet 失败后，也可以尝试 SSH（虽然很少用）
        try:
            logger.info("ConnectorFactory: falling back to SSH for %s (Telnet failed)", target_key)
            connector = await _try_protocol("ssh", params)
            return connector
        except Exception as exc:
            errors.append(("ssh", str(exc)))

    # --- 最终失败 ---
    detail = "; ".join(f"{proto}={msg}" for proto, msg in errors)
    raise ConnectionError(f"All connection attempts failed for {target_key}: {detail}")


# ---------------------------------------------------------------------------
# 便捷函数：从 asset row + 解密后的 credential 构建 connector
# ---------------------------------------------------------------------------


async def build_connector_for_asset(
    asset: dict[str, Any],
    credential_decrypted: dict[str, Any],
    *,
    prefer_protocol: str | None = None,
    allow_fallback: bool = True,
) -> BaseConnector:
    """从数据库记录构建连接器。

    asset: assets 表 row dict（含 host, port, protocol_pref, allow_telnet, id）
    credential_decrypted: 从 credential_service.get_credential_for_connector 拿到的明文字典

    这是上层 Service 调 Connector 的入口点。
    """
    prefer = prefer_protocol or asset.get("protocol_pref") or "ssh"
    host = asset.get("hostname") or asset.get("ip") or asset.get("host")
    if not host:
        raise ConnectionError(f"Asset {asset.get('id')} has no host or ip")
    # asyncpg 的 inet 列返回 IPv4Address/IPv6Address，AsyncSSH 要求 str
    host = str(host)

    # 连接超时来自全局配置（此前默认 10s 未接线，导致运维配置不生效）
    from ..config import get_settings

    connect_timeout = float(get_settings().ssh_connect_timeout_seconds)

    return await build_connector(
        host=host,
        port=int(asset.get("port") or 22),
        username=credential_decrypted["username"],
        password=credential_decrypted.get("password"),
        private_key=credential_decrypted.get("private_key"),
        passphrase=credential_decrypted.get("passphrase"),
        asset_id=asset.get("id"),
        timeout=connect_timeout,
        prefer_protocol=prefer,
        allow_telnet_fallback=allow_fallback,
        allow_telnet_flag=bool(asset.get("allow_telnet")),
    )
