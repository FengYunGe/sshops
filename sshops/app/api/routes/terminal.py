"""Terminal WebSocket 路由。

协议约定：
1. 客户端连接 /api/terminal/{asset_id}
2. 服务端 accept 后，客户端必须在 15s 内发送首条文本消息：
   {"type":"auth","token":"<JWT>","cols":100,"rows":30}
3. 服务端校验 Origin → 解析 Token → RBAC → 建立 SSH/Telnet 会话
4. 成功后服务端发送 {"type":"ready","protocol":"ssh","insecure":false,"asset":"..."}
5. 之后：客户端文本 {"type":"input","data":"ls\\n"} / {"type":"resize","cols":..,"rows":..}
   服务端二进制帧下发终端输出
6. 关闭码：4401 认证失败 / 4403 无权限 / 4408 握手超时 / 4502 连接目标失败

Token 只通过 WebSocket 消息传输，绝不放在 URL 或查询参数中。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging

from fastapi import APIRouter, WebSocket
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from ...config import get_settings
from ...exceptions import AppException, AuthException, ConnectionException, PermissionDeniedException
from ...services import auth_cookies, terminal_service

logger = logging.getLogger("sshops.api.terminal")

router = APIRouter(prefix="/api/terminal", tags=["terminal"])

_CLOSE_FORBIDDEN = 4403
_CLOSE_CONNECT = 4502


def _subprotocol_token(websocket: WebSocket) -> str | None:
    """从 Sec-WebSocket-Protocol 读取 token（浏览器 WS 无法设置 Authorization 头）。

    客户端约定：`new WebSocket(url, ["bearer", token])`，服务端回选 "bearer"。
    不在 URL/查询串传 token。
    """
    header = websocket.headers.get("sec-websocket-protocol") or ""
    parts = [part.strip() for part in header.split(",")]
    if len(parts) >= 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


async def _deny_handshake(websocket: WebSocket, status_code: int, error_code: str, message: str) -> None:
    """在 Accept 之前拒绝握手，返回标准 HTTP 状态码而非 101 + 关闭帧。"""
    await websocket.send_denial_response(
        JSONResponse(
            {"error_code": error_code, "message": message},
            status_code=status_code,
            headers={"WWW-Authenticate": "Bearer"},
        )
    )


def _origin_allowed(origin: str | None, host: str | None) -> bool:
    """校验 Origin，防止跨站 WebSocket 劫持。

    - 未配置 CORS：只允许与 Host 同源的浏览器请求；
    - 显式配置：只允许白名单；
    - 通配符：允许任意 Origin（无 Cookie 凭证，仍需首帧 JWT）。
    """
    if not origin:
        return True  # 非浏览器客户端通常不发送 Origin
    origins = get_settings().cors_origins
    if "*" in origins:
        return True
    if origins:
        return origin in origins
    from urllib.parse import urlsplit

    return bool(host) and urlsplit(origin).netloc == host


@router.websocket("/{asset_id}")
async def terminal_ws(websocket: WebSocket, asset_id: int) -> None:
    if not _origin_allowed(websocket.headers.get("origin"), websocket.headers.get("host")):
        await _deny_handshake(websocket, 403, "AUTH_FORBIDDEN", "Origin not allowed")
        return

    # 认证必须在 Accept 之前完成：未认证请求返回 401，不会建立 WS 会话或占用 SSH 资源。
    # 浏览器 Cookie 模式下，同源 WS 握手会自动携带 HttpOnly Cookie；Bearer 客户端仍走子协议。
    token = _subprotocol_token(websocket)
    auth_protocol = "bearer"
    if not token:
        token = websocket.cookies.get(auth_cookies.COOKIE_ACCESS)
        auth_protocol = "cookie"
    if not token:
        await _deny_handshake(websocket, 401, "AUTH_INVALID_TOKEN", "Missing bearer token")
        return
    try:
        claims = await terminal_service.parse_ws_token(token)
    except AuthException:
        await _deny_handshake(websocket, 401, "AUTH_INVALID_TOKEN", "Invalid or revoked token")
        return

    # 服务端只能选择客户端实际提供的子协议；Cookie 模式前端会显式提供 "cookie"
    offered = websocket.scope.get("subprotocols") or []
    await websocket.accept(subprotocol=auth_protocol if auth_protocol in offered else None)
    trace_id = getattr(websocket.state, "trace_id", None)
    try:
        cols = int(websocket.query_params.get("cols") or 100)
        rows = int(websocket.query_params.get("rows") or 30)
    except ValueError:
        cols, rows = 100, 30

    user_id = int(claims["sub"])

    # --- 建立会话 ---
    try:
        session = await terminal_service.open_terminal_session(
            asset_id=asset_id,
            user_id=user_id,
            width=max(20, min(cols, 500)),
            height=max(5, min(rows, 200)),
            trace_id=trace_id,
        )
    except PermissionDeniedException:
        await websocket.close(code=_CLOSE_FORBIDDEN)
        return
    except ConnectionException as exc:
        logger.info("terminal connect failed: %s", exc)
        with contextlib.suppress(Exception):
            await websocket.send_text(json.dumps({"type": "error", "message": "connection_failed"}))
        await websocket.close(code=_CLOSE_CONNECT)
        return
    except AppException as exc:
        logger.info("terminal open rejected: %s", exc)
        await websocket.close(code=_CLOSE_CONNECT)
        return

    await websocket.send_text(
        json.dumps(
            {
                "type": "ready",
                "protocol": session.protocol,
                "insecure": session.insecure,
                "asset": session.asset_name,
            }
        )
    )

    async def pump_output() -> None:
        async for chunk in session.reader:
            await websocket.send_bytes(chunk)

    output_task = asyncio.create_task(pump_output())

    ws_max_bytes = get_settings().ws_max_message_bytes

    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break

            if message.get("bytes") is not None:
                if len(message["bytes"]) > ws_max_bytes:
                    # 超大帧直接丢弃：防止客户端用二进制帧打满服务端内存
                    logger.warning("terminal ws binary frame exceeds %d bytes, dropped", ws_max_bytes)
                    continue
                await session.writer(message["bytes"])
                continue

            text = message.get("text")
            if not text:
                continue
            if len(text.encode("utf-8", "replace")) > ws_max_bytes:
                logger.warning("terminal ws text frame exceeds %d bytes, dropped", ws_max_bytes)
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                continue

            mtype = payload.get("type")
            if mtype == "input":
                data = str(payload.get("data") or "")
                if data:
                    await session.writer(data.encode("utf-8", errors="replace"))
            elif mtype == "resize":
                await session.connector.resize(
                    max(20, min(int(payload.get("cols") or 100), 500)),
                    max(5, min(int(payload.get("rows") or 30), 200)),
                )
            elif mtype == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:  # noqa: BLE001
        logger.debug("terminal receiver loop ended", exc_info=True)
    finally:
        output_task.cancel()
        with contextlib.suppress(Exception):
            await output_task
        await terminal_service.close_terminal_session(
            session,
            user_id=user_id,
            asset_id=asset_id,
            trace_id=trace_id,
        )
        with contextlib.suppress(Exception):
            await websocket.close()
