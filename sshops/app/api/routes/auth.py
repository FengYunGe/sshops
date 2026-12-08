"""Auth API 路由 —— 登录、登出、刷新。

职责：
- HTTP 协议适配、参数校验、响应映射
- 调用 services.auth 执行业务逻辑
- 不含业务规则、权限判断或事务控制
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from ...exceptions import AuthException, PermissionDeniedException, RateLimitedException
from ...schemas.auth import LoginRequest, LogoutRequest, RefreshRequest
from ...services import auth as auth_service
from ...services import auth_cookies
from .. import deps

logger = logging.getLogger("sshops.api.auth")

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login")
async def login(
    request: Request,
    body: LoginRequest,
    response: Response,
) -> dict[str, Any]:
    """用户名密码登录。

    默认返回 Access Token + Refresh Token（API 客户端）。
    浏览器发送 `X-Auth-Mode: cookie` 时改为写入 HttpOnly Cookie，响应中不再返回令牌。
    """
    trace_id = deps.get_trace_id(request)
    client_ip = request.client.host if request.client else None

    # 速率限制：IP + 用户名双维度，仅失败计数；连续失败会锁定账号
    limiter = auth_service.get_rate_limiter()
    allowed, retry_after = limiter.check(client_ip or "unknown", body.username)
    if not allowed:
        raise RateLimitedException(f"登录尝试过于频繁，请 {retry_after} 秒后重试")

    try:
        result = await auth_service.login(
            body.username,
            body.password,
            source_ip=client_ip,
            trace_id=trace_id,
        )
    except AuthException:
        limiter.record_failure(client_ip or "unknown", body.username)
        raise
    limiter.reset(body.username)

    if auth_cookies.cookie_mode_requested(request):
        if not auth_cookies.origin_allowed(request):
            raise PermissionDeniedException("跨站登录请求被拒绝")
        auth_cookies.set_auth_cookies(response, request, result)
        return {
            "cookie_mode": True,
            "access_expires_in": result["access_expires_in"],
            "refresh_expires_in": result["refresh_expires_in"],
            "user": result["user"],
        }
    return result


@router.post("/refresh")
async def refresh(
    request: Request,
    response: Response,
    body: RefreshRequest | None = None,
    _no_url_token: None = Depends(deps.reject_token_in_url()),
) -> dict[str, Any]:
    """用 Refresh Token 换新 Access Token（Refresh Token 轮换）。

    - Bearer 客户端：Refresh Token 必须放在 JSON Body；
    - Cookie 客户端：从 HttpOnly Cookie 读取，并校验 Origin + CSRF。
    """
    # 防御性二次检查（依赖已先拦截）
    if "refresh_token" in request.query_params:
        from ...exceptions import InvalidArgumentException

        raise InvalidArgumentException("refresh_token 必须放在 JSON 请求体中，不能通过 URL 传递")

    trace_id = deps.get_trace_id(request)
    client_ip = request.client.host if request.client else None

    body_token = body.refresh_token if body else None
    cookie_mode = auth_cookies.cookie_mode_requested(request) or not body_token
    if cookie_mode:
        if not auth_cookies.origin_allowed(request) or not auth_cookies.csrf_token_matches(request):
            raise PermissionDeniedException("CSRF validation failed")
        raw_token = request.cookies.get(auth_cookies.COOKIE_REFRESH)
    else:
        raw_token = body_token

    if not raw_token:
        raise AuthException("AUTH_INVALID_TOKEN", "缺少刷新令牌")

    try:
        result = await auth_service.refresh_access_token(
            raw_token,
            source_ip=client_ip,
            trace_id=trace_id,
        )
    except AuthException:
        # 刷新失败时清掉失效 Cookie，避免前端误以为仍处于登录状态
        if cookie_mode or auth_cookies.cookie_session_present(request):
            auth_cookies.clear_auth_cookies(response, request)
        raise

    if cookie_mode:
        auth_cookies.set_auth_cookies(response, request, result)
        return {
            "cookie_mode": True,
            "access_expires_in": result["access_expires_in"],
            "refresh_expires_in": result["refresh_expires_in"],
            "user": result["user"],
        }
    return result


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    response: Response,
    body: LogoutRequest | None = None,
    _no_url_token: None = Depends(deps.reject_token_in_url()),
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> None:
    """登出。

    Refresh Token 优先取 POST Body；Cookie 模式下取 HttpOnly Cookie。
    传入 refresh_token 可只撤销该一个；不传则撤销该用户全部 Refresh Token。
    """
    # 防御性二次检查（依赖已先拦截）
    if "refresh_token" in request.query_params:
        from ...exceptions import InvalidArgumentException

        raise InvalidArgumentException("refresh_token 必须放在 JSON 请求体中，不能通过 URL 传递")

    trace_id = deps.get_trace_id(request)
    refresh_token = (
        body.refresh_token if body and body.refresh_token else request.cookies.get(auth_cookies.COOKIE_REFRESH)
    )
    await auth_service.logout(
        current_user["user_id"],
        refresh_token=refresh_token,
        trace_id=trace_id,
    )
    jti = current_user.get("jti")
    exp = current_user.get("exp")
    if jti and exp:
        # 立即撤销当前 access token，避免登出后仍有 TTL 窗口
        await auth_service.revoke_access_token(str(jti), datetime.fromtimestamp(int(exp), tz=UTC))

    if current_user.get("auth_mode") == "cookie" or auth_cookies.cookie_session_present(request):
        auth_cookies.clear_auth_cookies(response, request)


@router.get("/me")
async def me(
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> dict[str, Any]:
    """返回当前访问令牌的基本信息（无 DB 查询）。"""
    return {
        "user_id": current_user["user_id"],
        "username": current_user["username"],
        "roles": current_user["roles"],
        "expires_at": current_user.get("exp"),
    }


@router.get("/permissions")
async def my_permissions(
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> dict[str, Any]:
    """当前用户的 RBAC 权限清单（role / asset_group / operation）。"""
    from ...repositories import users as user_repo

    rows = await user_repo.get_user_permissions(current_user["user_id"])
    return {
        "roles": current_user["roles"],
        "permissions": [dict(r) for r in rows],
        "operations": sorted({r["operation_type"] for r in rows}),
    }
