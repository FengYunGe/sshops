"""Terminal Service —— WebSocket 终端会话编排。

职责边界：
- 认证与授权（assistant: WS 的第一条消息携带 JWT，绝不放在 URL/query）
- 建立 Connector、打开 PTY、把 session 交给路由层做字节转发
- 记录审计（会话建立/关闭）与命令日志（会话级）

限制说明（必须显式记录，不得宣称可完全拦截）：
- 交互式终端发送的是按键流，不是完整命令行；本服务不做逐行命令拦截。
- 批量执行（bulk）场景的命令规则拦截是可靠的；交互式终端只能记录会话与
  提示风险，无法保证规则不可绕过。此限制已在 UI 与文档中标注。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from ..config import get_settings
from ..connectors import BaseConnector, TelnetConnector, build_connector_for_asset
from ..exceptions import (
    AuthException,
    ConnectionException,
    ErrorCode,
    InvalidArgumentException,
    PermissionDeniedException,
)
from ..repositories import assets as asset_repo
from ..repositories import audit_logs as audit_repo
from ..repositories import auth_tokens as auth_tokens_repo
from ..repositories import command_logs as cmd_log_repo
from ..repositories import users as users_repo
from . import auth as auth_service
from .credential_management import get_credential_for_connector

logger = logging.getLogger("sshops.services.terminal")


@dataclass
class TerminalSession:
    connector: BaseConnector
    reader: Any
    writer: Any
    protocol: str
    insecure: bool
    asset_name: str


# ---------------------------------------------------------------------------
# 每用户并发会话上限（资源保护：防止一个用户占满 SSH 连接与事件循环资源）
# ---------------------------------------------------------------------------

_session_counts: dict[int, int] = {}
_total_sessions = 0
_session_slot_lock = asyncio.Lock()


async def _acquire_session_slot(user_id: int) -> None:
    """占用一个会话槽位。达到单用户或全局上限时抛 InvalidArgumentException。"""
    global _total_sessions
    settings = get_settings()
    per_user = settings.terminal_max_sessions_per_user
    total_limit = settings.terminal_max_sessions_total
    async with _session_slot_lock:
        current = _session_counts.get(user_id, 0)
        if current >= per_user:
            raise InvalidArgumentException(f"终端会话数已达上限（{per_user}），请先关闭空闲会话")
        # 全局上限对齐 Ansible forks：防止多个用户各自"未超限"却把进程资源耗尽
        if total_limit > 0 and _total_sessions >= total_limit:
            raise InvalidArgumentException(f"终端会话总数已达服务上限（{total_limit}），请稍后重试")
        _session_counts[user_id] = current + 1
        _total_sessions += 1


async def _release_session_slot(user_id: int) -> None:
    """释放会话槽位（幂等：计数不为 0 才递减）。"""
    global _total_sessions
    async with _session_slot_lock:
        current = _session_counts.get(user_id, 0)
        if current > 0:
            _session_counts[user_id] = current - 1
            _total_sessions = max(0, _total_sessions - 1)
        if _session_counts.get(user_id) == 0:
            _session_counts.pop(user_id, None)


def active_session_count() -> int:
    """当前进程内活跃终端会话数（只读指标）。"""
    return _total_sessions


async def parse_ws_token(token: str) -> dict[str, Any]:
    """解析 WS 首条消息中的 token，并校验用户状态、token_version 与 jti 撤销。

    HTTP 与 WebSocket 必须使用同一套撤销语义，否则登出后仍可建立终端会话。
    """
    if not token:
        raise AuthException(ErrorCode.AUTH_INVALID_TOKEN, "终端握手缺少身份令牌")
    payload = auth_service.decode_access_token(token)
    user_id = int(payload["sub"])
    user = await users_repo.get_user_by_id(user_id)
    if user is None or not bool(user["is_active"]):
        raise AuthException(ErrorCode.AUTH_INVALID_TOKEN, "用户不存在或已被禁用")
    if int(payload.get("ver", 0)) != int(user["token_version"]):
        raise AuthException(ErrorCode.AUTH_TOKEN_REVOKED, "令牌已失效")
    jti = payload.get("jti")
    if jti and await auth_tokens_repo.is_access_token_revoked(str(jti)):
        raise AuthException(ErrorCode.AUTH_TOKEN_REVOKED, "令牌已失效")
    return payload


async def open_terminal_session(
    *,
    asset_id: int,
    user_id: int,
    width: int = 100,
    height: int = 30,
    trace_id: str | None = None,
) -> TerminalSession:
    """校验权限 → 解密凭据 → 建立连接 → 打开 PTY。"""
    asset = await asset_repo.get_asset(asset_id)
    if asset is None:
        raise PermissionDeniedException(f"资产 {asset_id} 不存在或无权访问")

    # 资产级 RBAC：terminal 操作 + 资产所属组
    ok = await auth_service.check_permission(
        user_id,
        "terminal",
        int(asset["group_id"]) if asset.get("group_id") is not None else None,
        action="terminal.open",
        trace_id=trace_id,
    )
    if not ok:
        await _audit_failed(user_id, asset_id, trace_id)
        raise PermissionDeniedException("没有该资产组的终端访问权限")

    credential_id = asset.get("credential_id")
    if not credential_id:
        raise ConnectionException(message="资产尚未绑定凭证")

    cred = await get_credential_for_connector(int(credential_id))

    # 会话槽位：凭据解密成功后再占位；连接失败立即释放。
    # 若在解密前占位，解密异常会泄漏槽位，最终把该用户永久挡在门外。
    await _acquire_session_slot(user_id)

    try:
        connector = await build_connector_for_asset(
            asset=asset,
            credential_decrypted=cred,
            prefer_protocol=asset.get("protocol_pref"),
            allow_fallback=True,
        )
        reader, writer = await connector.open_shell(width=width, height=height)
    except Exception as exc:
        await _release_session_slot(user_id)
        await audit_repo.log_event(
            action="terminal.open",
            object_type="asset",
            object_id=str(asset_id),
            result="failed",
            user_id=user_id,
            trace_id=trace_id,
            detail={"error": type(exc).__name__},
        )
        raise

    protocol = "telnet" if isinstance(connector, TelnetConnector) else "ssh"
    insecure = protocol == "telnet"

    await audit_repo.log_event(
        action="terminal.open",
        object_type="asset",
        object_id=str(asset_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        risk_flags=["telnet_plaintext"] if insecure else [],
        detail={"protocol": protocol},
    )
    # 会话级命令日志（channel 标记；command 为 NULL 表示交互式会话）
    try:
        await cmd_log_repo.insert_command_log(
            user_id=user_id,
            asset_id=asset_id,
            command=None,
            result_status="success",
            channel=protocol,
            insecure_channel=insecure,
        )
    except Exception as exc:
        logger.warning("Failed to write terminal session log: %s", exc)

    return TerminalSession(
        connector=connector,
        reader=reader,
        writer=writer,
        protocol=protocol,
        insecure=insecure,
        asset_name=str(asset.get("name") or ""),
    )


async def close_terminal_session(
    session: TerminalSession,
    *,
    user_id: int,
    asset_id: int,
    trace_id: str | None = None,
) -> None:
    try:
        await session.connector.close()
    except Exception:  # noqa: BLE001
        logger.debug("terminal connector close failed", exc_info=True)
    await _release_session_slot(user_id)
    await audit_repo.log_event(
        action="terminal.close",
        object_type="asset",
        object_id=str(asset_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={"protocol": session.protocol, "insecure": session.insecure},
    )


async def _audit_failed(user_id: int, asset_id: int, trace_id: str | None) -> None:
    await audit_repo.log_event(
        action="terminal.open",
        object_type="asset",
        object_id=str(asset_id),
        result="blocked",
        user_id=user_id,
        trace_id=trace_id,
        risk_flags=["rbac_denied"],
    )
