"""FastAPI Dependencies：HTTP 令牌鉴权、权限检查、trace_id 注入。

在路由中通过 Depends 注入，避免每个端点重复鉴权代码。
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ..exceptions import AuthException
from ..repositories import auth_tokens as auth_tokens_repo
from ..repositories import users as users_repo
from ..services import auth as auth_service
from ..services import auth_cookies

logger = logging.getLogger("sshops.api.deps")

_bearer_scheme = HTTPBearer(auto_error=False)


# ---------------------------------------------------------------------------
# 当前用户（从 Access Token 解析）
# ---------------------------------------------------------------------------


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> dict[str, Any]:
    """解析 Access Token，返回用户基本信息。

    支持两种来源：
    - `Authorization: Bearer <token>`（API 客户端，默认）；
    - HttpOnly Cookie `sshops_at`（浏览器 SPA）。
    Token 永远不接受 URL query/path 传递。
    """
    trace_id = getattr(request.state, "trace_id", None)

    cookie_token = request.cookies.get(auth_cookies.COOKIE_ACCESS)
    token = credentials.credentials if credentials is not None else cookie_token
    using_cookie = credentials is None and bool(cookie_token)

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error_code": "AUTH_INVALID_TOKEN", "message": "Missing bearer token", "trace_id": trace_id},
        )

    # Cookie 会话必须通过 Origin + CSRF 双重提交校验；只对非安全方法强制 CSRF。
    if using_cookie and (
        not auth_cookies.origin_allowed(request)
        or (request.method.upper() not in auth_cookies.SAFE_METHODS and not auth_cookies.csrf_token_matches(request))
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error_code": "AUTH_CSRF_FAILED", "message": "CSRF validation failed", "trace_id": trace_id},
        )

    try:
        payload = auth_service.decode_access_token(token)
    except AuthException as exc:
        raise HTTPException(
            status_code=401,
            detail={"error_code": exc.error_code, "message": exc.message, "trace_id": trace_id},
        ) from exc

    user_id = int(payload["sub"])

    # 校验用户当前状态与令牌版本：
    # - 账号被禁用/删除后，已签发的 access token 立即失效；
    # - 管理员重置密码会自增 token_version，改密前签发的 token 立即失效，
    #   无需等待剩余 TTL 自然过期。
    user = await users_repo.get_user_by_id(user_id)
    if user is None or not user["is_active"]:
        raise HTTPException(
            status_code=401,
            detail={"error_code": "AUTH_INVALID_TOKEN", "message": "User not found or inactive", "trace_id": trace_id},
        )
    if int(payload.get("ver", 0)) != int(user["token_version"]):
        raise HTTPException(
            status_code=401,
            detail={"error_code": "AUTH_TOKEN_REVOKED", "message": "Token has been revoked", "trace_id": trace_id},
        )

    # 登出后 access token 立即失效（jti 黑名单，TTL 后自动过期）
    jti = payload.get("jti")
    if jti and await auth_tokens_repo.is_access_token_revoked(str(jti)):
        raise HTTPException(
            status_code=401,
            detail={"error_code": "AUTH_TOKEN_REVOKED", "message": "Token has been revoked", "trace_id": trace_id},
        )

    return {
        "user_id": user_id,
        "username": payload["username"],
        "roles": payload.get("roles", []),
        "jti": jti,
        "exp": payload.get("exp"),
        "auth_mode": "cookie" if using_cookie else "bearer",
    }


# ---------------------------------------------------------------------------
# 权限检查依赖
# ---------------------------------------------------------------------------


class PermissionChecker:
    """可调用的 FastAPI Dependency，注入权限检查。

    用法：
        @app.get("/...")
        async def endpoint(
            current_user = Depends(get_current_user),
            _ = Depends(PermissionChecker("terminal")),
        ):
            ...
    """

    def __init__(
        self,
        operation_type: str,
        *,
        asset_group_from_param: str | None = None,  # 从 path/query 哪个参数取 asset_group_id
        action: str = "",
    ) -> None:
        self._operation_type = operation_type
        self._asset_group_param = asset_group_from_param
        self._action = action or f"api.{operation_type}"

    async def __call__(
        self,
        request: Request,
        current_user: dict[str, Any] = Depends(get_current_user),
    ) -> None:
        asset_group_id: int | None = None
        if self._asset_group_param:
            raw = request.path_params.get(self._asset_group_param) or request.query_params.get(self._asset_group_param)
            if raw is not None:
                with contextlib.suppress(ValueError):
                    asset_group_id = int(raw)

        trace_id = getattr(request.state, "trace_id", None)
        ok = await auth_service.check_permission(
            current_user["user_id"],
            self._operation_type,
            asset_group_id,
            action=self._action,
            trace_id=trace_id,
        )
        if not ok:
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "RBAC_FORBIDDEN",
                    "message": f"No permission for '{self._operation_type}'",
                    "trace_id": trace_id,
                },
            )


# ---------------------------------------------------------------------------
# 便捷预设
# ---------------------------------------------------------------------------


def require_permission(operation_type: str) -> Any:
    """返回 FastAPI Dependency。"""
    return PermissionChecker(operation_type)


def require_admin() -> Any:
    """要求 user_manage 权限。"""
    return PermissionChecker("user_manage")


def require_audit() -> Any:
    """要求 audit_view 权限。"""
    return PermissionChecker("audit_view")


def require_asset_manage() -> Any:
    return PermissionChecker("asset_manage")


def require_credential_manage() -> Any:
    return PermissionChecker("credential_manage")


def require_terminal() -> Any:
    return PermissionChecker("terminal")


def require_bulk_command() -> Any:
    return PermissionChecker("bulk_command")


def require_bulk_script() -> Any:
    return PermissionChecker("bulk_script")


def require_schedule_manage() -> Any:
    return PermissionChecker("schedule_manage")


# ---------------------------------------------------------------------------
# URL 令牌显式拒绝（防 refresh token 出现在 URL / 代理日志 / 浏览器历史）
# ---------------------------------------------------------------------------


def reject_token_in_url() -> Any:
    """返回 FastAPI Dependency：若请求 URL 含 refresh_token 查询参数则 400。

    必须声明在 get_current_user 之前，确保未授权请求也能被显式拒绝，
    而不是被 401 掩盖。
    """

    async def _check(request: Request) -> None:
        if "refresh_token" in request.query_params:
            from ..exceptions import InvalidArgumentException

            raise InvalidArgumentException("refresh_token 必须放在 JSON 请求体中，不能通过 URL 传递")

    return _check


# ---------------------------------------------------------------------------
# 从 Request 便捷获取
# ---------------------------------------------------------------------------


def get_trace_id(request: Request) -> str | None:
    return getattr(request.state, "trace_id", None)
