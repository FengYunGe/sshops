"""FastAPI 中间件：trace_id 生成、CORS、安全响应头、请求日志、请求体大小限制。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from time import perf_counter
from typing import TYPE_CHECKING, Any

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware

from .config import get_settings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import Request, Response


logger = logging.getLogger("sshops.http")


class TraceIdMiddleware(BaseHTTPMiddleware):
    """为每个请求生成/透传 trace_id，挂到 request.state。"""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        incoming = request.headers.get("X-Trace-ID")
        trace_id = incoming or uuid.uuid4().hex
        request.state.trace_id = trace_id

        start = perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            raise

        elapsed_ms = (perf_counter() - start) * 1000
        response.headers["X-Trace-ID"] = trace_id

        logger.info(
            "HTTP request completed",
            extra={
                "trace_id": trace_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "elapsed_ms": round(elapsed_ms, 2),
                "remote_addr": request.client.host if request.client else None,
            },
        )
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        path = request.url.path
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        # 现代浏览器已弃用 XSS Auditor；启用旧过滤器反而可能引入侧信道问题
        response.headers["X-XSS-Protection"] = "0"
        # 前端不把令牌放在 URL 中，禁止 Referer 泄露任何路径信息
        response.headers["Referrer-Policy"] = "no-referrer"
        # 禁止跨窗口引用与跨源读取，降低点击劫持与数据泄露面
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        # 健康检查/API/单页入口含内部状态或权限数据，禁止任何缓存；
        # 静态资源无内容哈希，要求每次 revalidate，避免升级后浏览器继续用旧 JS。
        if path.startswith("/health/") or path.startswith("/api/") or path in ("/", "/ui"):
            response.headers["Cache-Control"] = "no-store"
        elif path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "connect-src 'self'; "
            "style-src 'self'; "
            "style-src-elem 'self'; "
            "style-src-attr 'unsafe-inline'; "
            "script-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "object-src 'none'; "
            "img-src 'self' data: blob:;"
        )
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"

        # HSTS 只对 HTTPS 响应有意义；由反代传入 X-Forwarded-Proto 时同样启用
        forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if request.url.scheme == "https" or forwarded_proto == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response


class RequestBodyTooLarge(Exception):
    """请求体超过限制（由流式计数 receive 在读取过程中抛出）。"""


class RequestBodyTimeout(Exception):
    """请求体读取超时（客户端慢速发送/不发送）。"""


async def request_body_too_large_handler(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
    return JSONResponse(
        status_code=413,
        content={"error_code": "FILE_TOO_LARGE", "message": "请求体超过大小限制"},
    )


async def request_body_timeout_handler(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
    return JSONResponse(
        status_code=408,
        content={"error_code": "REQUEST_TIMEOUT", "message": "请求体读取超时"},
    )


class BodySizeLimitMiddleware:
    """限制请求体大小与读取时长。

    纯 ASGI 实现（逐块统计），覆盖 Content-Length 缺失/说谎的 chunked 请求；
    此前只检查 Content-Length 头，攻击者可用 chunked 编码绕过限制打满内存。
    超限抛 RequestBodyTooLarge，超时抛 RequestBodyTimeout，由全局异常处理器统一转换。
    """

    def __init__(self, app: Any, max_bytes: int, read_timeout_seconds: int = 30) -> None:
        self.app = app
        self._max_bytes = max_bytes
        self._read_timeout = max(1, read_timeout_seconds)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        received = 0

        async def counting_receive() -> dict[str, Any]:
            nonlocal received
            try:
                message: dict[str, Any] = await asyncio.wait_for(receive(), timeout=self._read_timeout)
            except TimeoutError:
                raise RequestBodyTimeout() from None
            if message["type"] == "http.request":
                received += len(message.get("body", b"") or b"")
                if received > self._max_bytes:
                    raise RequestBodyTooLarge()
            return message

        await self.app(scope, counting_receive, send)


def register_middlewares(app: object) -> None:
    """在 FastAPI 应用上注册中间件。调用顺序从下往上执行（执行时从上往下）。"""
    from starlette.applications import Starlette

    settings = get_settings()
    assert isinstance(app, Starlette)

    # 中间件堆叠顺序：最外层先初始化、最后执行（CORS → 请求体限制 → 安全头 → trace_id）
    # 默认不启用 CORS；显式配置的通配符不允许携带凭证，避免反射任意 Origin。
    if settings.cors_origins:
        wildcard = "*" in settings.cors_origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"] if wildcard else list(settings.cors_origins),
            allow_credentials=not wildcard,
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-Trace-ID",
                "X-CSRF-Token",
                "X-Auth-Mode",
            ],
            max_age=3600,
        )

    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=settings.http_max_body_bytes,
        read_timeout_seconds=settings.http_body_read_timeout_seconds,
    )

    # 请求体超限/超时的统一响应（异常在路由层抛出，经 Starlette 异常包装转换）
    app.add_exception_handler(RequestBodyTooLarge, request_body_too_large_handler)
    app.add_exception_handler(RequestBodyTimeout, request_body_timeout_handler)

    app.add_middleware(SecurityHeadersMiddleware)

    app.add_middleware(TraceIdMiddleware)
