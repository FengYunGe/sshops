"""统一异常体系 + 错误码 + FastAPI 异常处理器。

所有异常最终映射为统一 JSON 响应：
    {"error_code": "...", "message": "...", "detail": {...}, "trace_id": "..."}
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

if TYPE_CHECKING:
    from fastapi import Request

# ---------------------------------------------------------------------------
# 错误码枚举
# ---------------------------------------------------------------------------


class ErrorCode:
    """稳定错误码常量。"""

    # 认证 (401)
    AUTH_INVALID_CREDENTIALS = "AUTH_INVALID_CREDENTIALS"
    AUTH_INVALID_TOKEN = "AUTH_INVALID_TOKEN"
    AUTH_TOKEN_EXPIRED = "AUTH_TOKEN_EXPIRED"
    AUTH_TOKEN_REVOKED = "AUTH_TOKEN_REVOKED"
    AUTH_REFRESH_TOKEN_REVOKED = "AUTH_REFRESH_TOKEN_REVOKED"
    AUTH_REFRESH_TOKEN_REPLAYED = "AUTH_REFRESH_TOKEN_REPLAYED"

    # 权限 (403)
    RBAC_FORBIDDEN = "RBAC_FORBIDDEN"
    RBAC_ASSET_FORBIDDEN = "RBAC_ASSET_FORBIDDEN"
    RBAC_NOT_LAST_ADMIN = "RBAC_NOT_LAST_ADMIN"

    # 参数 (422 / 400)
    VALIDATION_ERROR = "VALIDATION_ERROR"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"

    # 资源不存在 (404)
    NOT_FOUND = "NOT_FOUND"
    USER_NOT_FOUND = "USER_NOT_FOUND"
    ROLE_NOT_FOUND = "ROLE_NOT_FOUND"
    ASSET_NOT_FOUND = "ASSET_NOT_FOUND"
    CREDENTIAL_NOT_FOUND = "CREDENTIAL_NOT_FOUND"
    COMMAND_RULE_NOT_FOUND = "COMMAND_RULE_NOT_FOUND"
    JOB_NOT_FOUND = "JOB_NOT_FOUND"
    SCHEDULE_NOT_FOUND = "SCHEDULE_NOT_FOUND"
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"

    # 业务规则 (400)
    RULE_BLOCKED = "RULE_BLOCKED"
    RULE_CONFIRM_REQUIRED = "RULE_CONFIRM_REQUIRED"
    CONFIRM_TOKEN_INVALID = "CONFIRM_TOKEN_INVALID"
    CONFIRM_TOKEN_EXPIRED = "CONFIRM_TOKEN_EXPIRED"
    ASSET_RELATION_CYCLE = "ASSET_RELATION_CYCLE"
    ASSET_CREDENTIAL_IN_USE = "ASSET_CREDENTIAL_IN_USE"
    ROLE_IN_USE = "ROLE_IN_USE"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"

    # 冲突 (409)
    CONFLICT = "CONFLICT"

    # 远程连接 (502)
    CONNECT_FAILED = "CONNECT_FAILED"
    AUTH_FAILED = "AUTH_FAILED"
    TIMEOUT = "TIMEOUT"
    HOST_KEY_FAILED = "HOST_KEY_FAILED"
    PROTOCOL_ERROR = "PROTOCOL_ERROR"
    UNSUPPORTED_PROTOCOL = "UNSUPPORTED_PROTOCOL"
    PROTOCOL_DOWNGRADED = "PROTOCOL_DOWNGRADED"
    TELNET_INSECURE = "TELNET_INSECURE"

    # 批量/调度 (400)
    JOB_RUNNING = "JOB_RUNNING"
    JOB_NOT_RUNNING = "JOB_NOT_RUNNING"
    SCHEDULE_DISABLED = "SCHEDULE_DISABLED"
    OVERLAP_BLOCKED = "OVERLAP_BLOCKED"

    # 文件/SFTP (400)
    PATH_TRAVERSAL = "PATH_TRAVERSAL"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"

    # Webhook (400)
    WEBHOOK_SSRF_BLOCKED = "WEBHOOK_SSRF_BLOCKED"

    # 安全 (403)
    ENCRYPTION_ERROR = "ENCRYPTION_ERROR"
    RATE_LIMITED = "RATE_LIMITED"

    # 系统 (500)
    INTERNAL_ERROR = "INTERNAL_ERROR"
    DB_CONNECTION_FAILED = "DB_CONNECTION_FAILED"
    DB_QUERY_FAILED = "DB_QUERY_FAILED"


# ---------------------------------------------------------------------------
# 基础异常类
# ---------------------------------------------------------------------------


class AppException(Exception):
    """SSHops 所有业务异常的基类。"""

    def __init__(
        self,
        error_code: str,
        message: str,
        http_status: int = 400,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.http_status = http_status
        self.detail = detail or {}


# --- 认证 ---


class AuthException(AppException):
    def __init__(
        self,
        error_code: str = ErrorCode.AUTH_INVALID_CREDENTIALS,
        message: str = "认证失败",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(error_code, message, http_status=401, detail=detail)


# --- 权限 ---


class PermissionDeniedException(AppException):
    def __init__(
        self,
        message: str = "没有操作权限",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(ErrorCode.RBAC_FORBIDDEN, message, http_status=403, detail=detail)


# --- 资源不存在 ---


class NotFoundException(AppException):
    def __init__(
        self,
        resource: str,
        resource_id: Any | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        message = "请求的资源不存在"
        if resource_id is not None:
            message += f"（{resource_id}）"
        code = f"{resource.upper()}_NOT_FOUND"
        super().__init__(code, message, http_status=404, detail=detail)


# --- 参数校验 ---


class ValidationException(AppException):
    def __init__(
        self,
        message: str = "参数校验失败",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(ErrorCode.VALIDATION_ERROR, message, http_status=422, detail=detail)


class InvalidArgumentException(AppException):
    def __init__(
        self,
        message: str = "参数无效",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(ErrorCode.INVALID_ARGUMENT, message, http_status=400, detail=detail)


class ConflictException(AppException):
    """资源冲突（409），如唯一字段已被活动记录占用。"""

    def __init__(
        self,
        message: str = "资源冲突",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(ErrorCode.CONFLICT, message, http_status=409, detail=detail)


# --- 命令规则 ---


class RuleBlockedException(AppException):
    def __init__(self, detail: dict[str, Any] | None = None) -> None:
        super().__init__(
            ErrorCode.RULE_BLOCKED,
            "命令被风险规则拦截",
            http_status=400,
            detail=detail,
        )


class RuleConfirmException(AppException):
    def __init__(self, detail: dict[str, Any] | None = None) -> None:
        super().__init__(
            ErrorCode.RULE_CONFIRM_REQUIRED,
            "该命令需要显式确认",
            http_status=402,
            detail=detail,
        )


# --- SSH/连接 ---


class ConnectionException(AppException):
    def __init__(
        self,
        error_code: str = ErrorCode.CONNECT_FAILED,
        message: str = "连接目标主机失败",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(error_code, message, http_status=502, detail=detail)


class HostKeyException(ConnectionException):
    def __init__(self, detail: dict[str, Any] | None = None) -> None:
        super().__init__(
            ErrorCode.HOST_KEY_FAILED,
            "SSH 主机密钥校验失败",
            detail=detail,
        )


class AuthFailedException(ConnectionException):
    def __init__(self, detail: dict[str, Any] | None = None) -> None:
        super().__init__(
            ErrorCode.AUTH_FAILED,
            "目标主机认证失败",
            detail=detail,
        )


# --- 加密 ---


class EncryptionException(AppException):
    def __init__(self, message: str = "加密或解密失败") -> None:
        super().__init__(ErrorCode.ENCRYPTION_ERROR, message, http_status=500)


# --- 数据库 ---


class DatabaseException(AppException):
    def __init__(
        self,
        message: str = "数据库操作失败",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(ErrorCode.DB_QUERY_FAILED, message, http_status=500, detail=detail)


# --- 速率限制 ---


class RateLimitedException(AppException):
    def __init__(self, message: str = "请求过于频繁，请稍后重试") -> None:
        super().__init__(ErrorCode.RATE_LIMITED, message, http_status=429)


# ---------------------------------------------------------------------------
# FastAPI 异常处理器
# ---------------------------------------------------------------------------


async def request_validation_exception_handler(request: Request, exc: Any) -> JSONResponse:
    """请求体/参数校验失败 → 统一中文提示，指出具体字段。"""
    trace_id = getattr(request.state, "trace_id", None)
    msg_map = {
        "Field required": "必填",
        "Input should be a valid integer": "必须是整数",
        "Input should be a valid string": "必须是字符串",
        "Input should be greater than or equal to 0": "不能小于 0",
        "Input should be greater than 0": "必须大于 0",
        "Input should be less than or equal to 65535": "不能大于 65535",
        "String should have at least 8 characters": "长度至少 8 位",
        "String should have at most 128 characters": "长度不能超过 128 位",
    }
    # Pydantic v2 的 ctx 可能包含 ValueError 等不可 JSON 序列化对象，
    # 必须先经 jsonable_encoder 规范化，否则异常处理器自身会抛 TypeError → 500
    errors = jsonable_encoder(exc.errors()) if hasattr(exc, "errors") else []

    parts: list[str] = []
    for err in errors[:5]:
        loc = ".".join(str(x) for x in err.get("loc", []) if x not in ("body", "query", "path"))
        msg = str(err.get("msg", "参数无效"))
        msg = msg_map.get(msg, msg)
        msg = msg.removeprefix("Value error, ")
        parts.append(f"{loc}：{msg}" if loc else msg)
    message = "参数校验失败" + ("：" + "；".join(parts) if parts else "")
    payload: dict[str, Any] = {
        "error_code": ErrorCode.VALIDATION_ERROR,
        "message": message,
        "detail": {"errors": errors},
    }
    if trace_id:
        payload["trace_id"] = trace_id
    return JSONResponse(status_code=422, content=payload)


async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
    trace_id = getattr(request.state, "trace_id", None)
    payload: dict[str, Any] = {
        "error_code": exc.error_code,
        "message": exc.message,
        "detail": exc.detail,
    }
    if trace_id:
        payload["trace_id"] = trace_id
    return JSONResponse(status_code=exc.http_status, content=payload)


async def connector_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Connector 层连接异常 → 502，避免泄漏为 500。"""
    from .connectors.base import AuthenticationError, HostKeyMismatchError

    if isinstance(exc, HostKeyMismatchError):
        code, message = ErrorCode.HOST_KEY_FAILED, "SSH 主机密钥校验失败，请确认目标主机身份"
    elif isinstance(exc, AuthenticationError):
        code, message = ErrorCode.AUTH_FAILED, "目标主机认证失败，请检查用户名、密码或密钥"
    else:
        code, message = ErrorCode.CONNECT_FAILED, "连接目标主机失败"

    trace_id = getattr(request.state, "trace_id", None)
    payload: dict[str, Any] = {"error_code": code, "message": message, "detail": {}}
    if trace_id:
        payload["trace_id"] = trace_id
    return JSONResponse(status_code=502, content=payload)


async def unique_violation_handler(request: Request, exc: Exception) -> JSONResponse:
    """数据库唯一约束冲突 → 409，避免活动重名被当作 500。"""
    trace_id = getattr(request.state, "trace_id", None)
    payload: dict[str, Any] = {
        "error_code": ErrorCode.CONFLICT,
        "message": "已存在同名记录，请更换名称后重试",
        "detail": {},
    }
    if trace_id:
        payload["trace_id"] = trace_id
    return JSONResponse(status_code=409, content=payload)


async def data_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """数据库数据类型/范围错误 → 422。

    典型场景：路径 ID 超出 bigint 范围（如 2^63、10^32）被透传给 asyncpg，
    此前会以未捕获异常形式返回 500。统一映射为参数校验失败。
    """
    trace_id = getattr(request.state, "trace_id", None)
    payload: dict[str, Any] = {
        "error_code": ErrorCode.INVALID_ARGUMENT,
        "message": "参数超出允许范围或类型不正确",
        "detail": {},
    }
    if trace_id:
        payload["trace_id"] = trace_id
    return JSONResponse(status_code=422, content=payload)


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """未知异常 → 500，内部日志记录完整堆栈，客户端仅返回通用错误。"""
    import logging

    logger = logging.getLogger("sshops.error")
    logger.exception(
        "Unhandled exception",
        extra={"trace_id": getattr(request.state, "trace_id", None)},
    )
    trace_id = getattr(request.state, "trace_id", None)
    payload: dict[str, Any] = {
        "error_code": ErrorCode.INTERNAL_ERROR,
        "message": "服务器内部错误，请稍后重试",
    }
    if trace_id:
        payload["trace_id"] = trace_id
    return JSONResponse(status_code=500, content=payload)
