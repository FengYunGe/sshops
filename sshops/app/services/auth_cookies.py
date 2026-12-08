"""浏览器 Cookie 会话工具（HttpOnly + CSRF 双重提交）。

设计目标：
- 浏览器 SPA 不再把 JWT 写入 localStorage，降低 XSS 后令牌被直接窃取的风险；
- API 客户端继续使用 `Authorization: Bearer`，行为完全不变；
- Cookie 模式由请求头 `X-Auth-Mode: cookie` 显式选择，避免改变既有客户端语义；
- 所有非安全方法必须携带 `X-CSRF-Token`，与其非 HttpOnly Cookie 做双重提交校验。

Cookie 布局：
- `sshops_at`  Access Token，HttpOnly，Path=/；
- `sshops_rt`  Refresh Token，HttpOnly，Path=/api/auth；
- `sshops_csrf` CSRF Token，非 HttpOnly（前端需读取后放入请求头），Path=/。

SameSite 使用 Lax：阻断跨站 POST（CSRF 主防线），同时允许外部链接顶层 GET 打开 UI；
跨站场景另有 Origin 校验与 CSRF 双重提交兜底。
"""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..config import get_settings

if TYPE_CHECKING:
    from fastapi import Request, Response

COOKIE_ACCESS = "sshops_at"
COOKIE_REFRESH = "sshops_rt"
COOKIE_CSRF = "sshops_csrf"

COOKIE_MODE_HEADER = "x-auth-mode"
COOKIE_MODE_VALUE = "cookie"
CSRF_HEADER = "X-CSRF-Token"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def cookie_mode_requested(request: Request) -> bool:
    """客户端是否显式选择浏览器 Cookie 会话模式。"""
    return (request.headers.get(COOKIE_MODE_HEADER) or "").strip().lower() == COOKIE_MODE_VALUE


def request_is_secure(request: Request) -> bool:
    """判断外部访问是否 HTTPS（兼容反向代理 X-Forwarded-Proto）。"""
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def origin_allowed(request: Request) -> bool:
    """Cookie 模式下非安全请求的 Origin 校验（CSRF 之外的纵深防御）。

    - 无 Origin：非浏览器客户端，允许（仍受 CSRF 头约束）；
    - 配置了 CORS 白名单：只允许白名单；
    - 未配置：要求与 Host 同源。
    """
    origin = request.headers.get("origin")
    if not origin:
        return True
    origins = get_settings().cors_origins
    if "*" in origins:
        return True
    if origins:
        return origin in origins
    host = request.headers.get("host")
    return bool(host) and urlsplit(origin).netloc == host


def set_auth_cookies(response: Response, request: Request, tokens: dict[str, Any]) -> None:
    """把登录/刷新结果写入 HttpOnly Cookie，并轮换 CSRF Token。"""
    secure = request_is_secure(request)
    access_age = int(tokens.get("access_expires_in") or get_settings().jwt_access_expire_minutes * 60)
    refresh_age = int(tokens.get("refresh_expires_in") or get_settings().jwt_refresh_expire_days * 86400)

    response.set_cookie(
        COOKIE_ACCESS,
        str(tokens["access_token"]),
        max_age=access_age,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
    response.set_cookie(
        COOKIE_REFRESH,
        str(tokens["refresh_token"]),
        max_age=refresh_age,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/api/auth",
    )
    # CSRF Token 必须可被前端读取后放入请求头；它不是凭证，泄露也无法单独读取数据
    response.set_cookie(
        COOKIE_CSRF,
        secrets.token_urlsafe(32),
        max_age=refresh_age,
        httponly=False,
        samesite="lax",
        secure=secure,
        path="/",
    )


def clear_auth_cookies(response: Response, request: Request) -> None:
    """清除全部会话 Cookie（登出、刷新失败、服务端撤销）。"""
    secure = request_is_secure(request)
    response.delete_cookie(COOKIE_ACCESS, path="/", httponly=True, samesite="lax", secure=secure)
    response.delete_cookie(COOKIE_REFRESH, path="/api/auth", httponly=True, samesite="lax", secure=secure)
    response.delete_cookie(COOKIE_CSRF, path="/", httponly=False, samesite="lax", secure=secure)


def csrf_token_matches(request: Request) -> bool:
    """校验 CSRF 双重提交：Cookie 值与请求头值必须一致且非空。"""
    cookie = request.cookies.get(COOKIE_CSRF) or ""
    header = request.headers.get(CSRF_HEADER) or ""
    if not cookie or not header:
        return False
    return secrets.compare_digest(cookie, header)


def cookie_session_present(request: Request) -> bool:
    """请求是否携带 Cookie 会话（用于决定清理行为）。"""
    return bool(request.cookies.get(COOKIE_ACCESS) or request.cookies.get(COOKIE_REFRESH))
