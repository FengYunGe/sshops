"""身份认证与 RBAC 服务。

职责：
- Argon2id 密码哈希
- JWT 签发（AccessToken）和验证
- Refresh Token 持久化、轮换、重放检测
- RBAC 三维度权限检查（role × asset_group × operation_type）
- 登录限速
"""

from __future__ import annotations

import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import argon2
import argon2.exceptions
import jwt

from ..config import (
    ARGON2ID_HASH_LEN,
    ARGON2ID_MEM_COST_KIB,
    ARGON2ID_PARALLELISM,
    ARGON2ID_TIME_COST,
    get_settings,
)
from ..db.pool import get_pool
from ..exceptions import (
    AuthException,
    PermissionDeniedException,
)
from ..repositories import assets as asset_repo
from ..repositories import audit_logs as audit_repo
from ..repositories import auth_tokens as auth_tokens_repo
from ..repositories import refresh_tokens as rt_repo
from ..repositories import users as users_repo

logger = logging.getLogger("sshops.services.auth")

# Argon2id 配置（固定常量，运行时不修改）
_ARGON2 = argon2.PasswordHasher(
    time_cost=ARGON2ID_TIME_COST,
    memory_cost=ARGON2ID_MEM_COST_KIB,
    parallelism=ARGON2ID_PARALLELISM,
    hash_len=ARGON2ID_HASH_LEN,
    type=argon2.Type.ID,
)


# ---------------------------------------------------------------------------
# 密码哈希
# ---------------------------------------------------------------------------


def hash_password(password: str) -> str:
    """Argon2id 哈希密码，返回编码后的字符串。"""
    return _ARGON2.hash(password.encode())


# 用户名不存在时也执行一次真实 Argon2 校验，消除登录耗时差异（防用户名枚举）
_DUMMY_PASSWORD_HASH = _ARGON2.hash(secrets.token_urlsafe(32).encode())


def verify_password(password: str, password_hash: str) -> bool:
    """验证密码是否匹配哈希。"""
    try:
        _ARGON2.verify(password_hash, password.encode())
        return True
    except argon2.exceptions.VerifyMismatchError:
        return False
    except argon2.exceptions.InvalidHashError:
        # 哈希串格式损坏 / 非 Argon2 编码：视为验证失败，不向调用方泄露细节
        logger.warning("Stored password hash is invalid or not Argon2-encoded")
        return False
    except argon2.exceptions.Argon2Error as exc:
        logger.warning("Argon2 verification exception: %s", exc)
        return False


# ---------------------------------------------------------------------------
# JWT Access Token
# ---------------------------------------------------------------------------


def _issue_access_token(user_id: int, username: str, roles: list[str], token_version: int = 0) -> tuple[str, datetime]:
    """签发 Access Token。返回 (token, expire_at)。

    `ver` 与 users.token_version 对应：管理员重置密码时自增，
    使改密前签发的 token 在剩余 TTL 内也立即失效。
    """
    settings = get_settings()
    now = datetime.now(UTC)
    expire_at = now + timedelta(minutes=settings.jwt_access_expire_minutes)

    payload: dict[str, Any] = {
        # PyJWT 2.10+ 强制 sub 必须是字符串（RFC 7519），消费方统一 int() 还原
        "sub": str(user_id),
        "username": username,
        "roles": roles,
        "ver": token_version,
        "jti": str(uuid.uuid4()),
        "iat": int(now.timestamp()),
        "exp": int(expire_at.timestamp()),
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, expire_at


def decode_access_token(token: str) -> dict[str, Any]:
    """验证并解码 Access Token。失败抛 AuthException。"""
    settings = get_settings()
    try:
        return jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthException(
            AuthException.AUTH_TOKEN_EXPIRED if hasattr(AuthException, "AUTH_TOKEN_EXPIRED") else "AUTH_TOKEN_EXPIRED",
            "访问令牌已过期",
        ) from exc
    except jwt.InvalidTokenError as exc:
        raise AuthException("AUTH_INVALID_TOKEN", "身份令牌无效或已过期") from exc


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------


async def login(
    username: str,
    password: str,
    *,
    source_ip: str | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """验证账号密码，签发双令牌。

    失败抛出 AuthException；成功返回完整令牌数据。
    """
    user = await users_repo.get_user_by_username(username)

    # 无论用户是否存在都执行一次 Argon2 校验，避免通过响应耗时枚举用户名
    password_hash = user["password_hash"] if user is not None else _DUMMY_PASSWORD_HASH
    password_ok = verify_password(password, password_hash)

    if user is None or not user["is_active"] or not password_ok:
        # 失败路径统一写审计：用户不存在也写一次，使“存在+错密码”与“不存在”的耗时
        # 都包含一次 DB 写入，进一步压缩时序枚举窗口。
        reason = "user_not_found" if user is None else ("user_disabled" if not user["is_active"] else "wrong_password")
        await audit_repo.log_event(
            action="auth.login_failed",
            object_type="user",
            object_id=str(user["id"]) if user is not None else username,
            result="failed",
            source_ip=source_ip,
            trace_id=trace_id,
            detail={"reason": reason},
        )
        # 统一错误信息，不区分“用户不存在/已禁用/密码错误”
        raise AuthException("AUTH_INVALID_CREDENTIALS", "用户名或密码错误")

    # 获取角色和权限
    roles = await users_repo.get_user_roles(user["id"])
    role_names = [r["name"] for r in roles]

    # 签发令牌
    access_token, _ = _issue_access_token(user["id"], user["username"], role_names, int(user["token_version"]))
    refresh_raw, refresh_record = await rt_repo.create_refresh_token(
        user["id"],
        expires_days=get_settings().jwt_refresh_expire_days,
    )

    # 更新 last_login_at
    await users_repo.update_last_login(user["id"])

    await audit_repo.log_event(
        action="auth.login_success",
        object_type="user",
        object_id=str(user["id"]),
        result="success",
        source_ip=source_ip,
        trace_id=trace_id,
    )

    # 构建 user response
    user_response = {
        "id": user["id"],
        "username": user["username"],
        "email": user["email"],
        "full_name": user["full_name"],
        "is_active": user["is_active"],
        "last_login_at": user["last_login_at"].isoformat() if user["last_login_at"] else None,
        "created_at": user["created_at"].isoformat(),
        "roles": [{"id": r["id"], "name": r["name"], "description": r["description"]} for r in roles],
    }

    return {
        "access_token": access_token,
        "refresh_token": refresh_raw,
        "token_type": "bearer",
        "access_expires_in": get_settings().jwt_access_expire_minutes * 60,
        "refresh_expires_in": get_settings().jwt_refresh_expire_days * 86400,
        "user": user_response,
    }


async def refresh_access_token(
    raw_refresh_token: str,
    *,
    source_ip: str | None = None,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """用 Refresh Token 换新 Access Token（Refresh Token 轮换）。"""
    record = await rt_repo.get_refresh_token(raw_refresh_token)
    if record is None:
        raise AuthException("AUTH_INVALID_TOKEN", "刷新令牌无效")
    if record["revoked_at"] is not None:
        # 重放检测：如果该 token 已被撤销，可能是攻击者盗刷。
        # 保守策略：撤销该用户所有 Refresh Token
        await rt_repo.revoke_all_for_user(record["user_id"])
        await audit_repo.log_event(
            action="auth.refresh_replayed",
            object_type="user",
            object_id=str(record["user_id"]),
            result="blocked",
            source_ip=source_ip,
            trace_id=trace_id,
            risk_flags=["refresh_token_replay"],
        )
        raise AuthException("AUTH_REFRESH_TOKEN_REPLAYED", "刷新令牌已被撤销")
    if record["expires_at"] < datetime.now(UTC):
        raise AuthException("AUTH_REFRESH_TOKEN_REPLAYED", "刷新令牌已过期")

    # 先确认用户仍然有效，再轮换令牌，避免“旧 token 已吊销但响应失败”
    user = await users_repo.get_user_by_id(record["user_id"])
    if user is None or not user["is_active"]:
        raise AuthException("AUTH_INVALID_TOKEN", "用户不存在或已被禁用")

    roles = await users_repo.get_user_roles(user["id"])
    role_names = [r["name"] for r in roles]

    # 生成新 Refresh Token 并吊销旧 token（同一事务）
    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        new_raw, new_record = await rt_repo.create_refresh_token(
            record["user_id"],
            expires_days=get_settings().jwt_refresh_expire_days,
            rotated_from_id=record["id"],
            connection=conn,
        )
        await rt_repo.revoke_token(record["id"], connection=conn)
        await rt_repo.mark_used(new_record["id"])

    access_token, _ = _issue_access_token(user["id"], user["username"], role_names, int(user["token_version"]))

    user_response = {
        "id": user["id"],
        "username": user["username"],
        "email": user["email"],
        "full_name": user["full_name"],
        "is_active": user["is_active"],
        "last_login_at": user["last_login_at"].isoformat() if user["last_login_at"] else None,
        "created_at": user["created_at"].isoformat(),
        "roles": [{"id": r["id"], "name": r["name"], "description": r["description"]} for r in roles],
    }

    return {
        "access_token": access_token,
        "refresh_token": new_raw,
        "token_type": "bearer",
        "access_expires_in": get_settings().jwt_access_expire_minutes * 60,
        "refresh_expires_in": get_settings().jwt_refresh_expire_days * 86400,
        "user": user_response,
    }


async def logout(
    user_id: int,
    refresh_token: str | None = None,
    *,
    trace_id: str | None = None,
) -> None:
    """登出：撤销指定 Refresh Token（或撤销该用户全部令牌）。"""
    if refresh_token:
        record = await rt_repo.get_refresh_token(refresh_token)
        if record is not None:
            await rt_repo.revoke_token(record["id"])
    else:
        await rt_repo.revoke_all_for_user(user_id)

    await audit_repo.log_event(
        action="auth.logout",
        object_type="user",
        object_id=str(user_id),
        result="success",
        trace_id=trace_id,
    )


async def revoke_access_token(jti: str, expires_at: datetime) -> None:
    """登出时撤销当前 access token，直至其自然过期。"""
    await auth_tokens_repo.revoke_access_token(jti, expires_at)


# ---------------------------------------------------------------------------
# RBAC 权限检查
# ---------------------------------------------------------------------------


async def check_permission(
    user_id: int,
    operation_type: str,
    asset_group_id: int | None = None,
    *,
    action: str = "",  # 审计用
    trace_id: str | None = None,
) -> bool:
    """检查用户是否有权执行 operation_type（可选 asset_group 范围）。

    返回 True 表示授权。不通过时抛出 PermissionDeniedException。
    """
    has = await users_repo.user_has_permission(user_id, operation_type, asset_group_id)
    if not has:
        await audit_repo.log_event(
            action=action or "rbac.denied",
            object_type="permission",
            object_id=f"{operation_type}:group={asset_group_id or 'all'}",
            result="blocked",
            trace_id=trace_id,
            detail={"user_id": user_id},
        )
        return False
    return True


async def assert_permission(
    user_id: int,
    operation_type: str,
    asset_group_id: int | None = None,
) -> None:
    """权限不够时直接抛 PermissionDeniedException（不返回 False）。"""
    if not await check_permission(user_id, operation_type, asset_group_id):
        raise PermissionDeniedException(
            f"No permission for '{operation_type}'" + (f" on asset_group={asset_group_id}" if asset_group_id else "")
        )


async def assert_any_permission(
    user_id: int,
    *operation_types: str,
    trace_id: str | None = None,
) -> None:
    """任一操作权限存在即放行（不限定资产组）。

    用于脚本/规则/作业等读取入口及批量预览：组级授权用户也应通过功能检查，
    具体数据范围由调用方后续的 scope/归属过滤保证。
    """
    if await users_repo.user_has_any_permission(user_id, list(operation_types)):
        return

    joined = "|".join(operation_types)
    await audit_repo.log_event(
        action="rbac.denied",
        object_type="permission",
        object_id=joined,
        result="blocked",
        trace_id=trace_id,
        detail={"user_id": user_id},
    )
    raise PermissionDeniedException(f"缺少所需权限：{', '.join(operation_types)}")


async def can_view_all(user_id: int) -> bool:
    """是否可跨用户查看作业/定时任务（超级管理员或审计角色）。"""
    if await users_repo.has_role(user_id, "super_admin"):
        return True
    return bool(await users_repo.user_has_permission(user_id, "audit_view"))


@dataclass(frozen=True)
class Scope:
    """资产组数据授权范围。

    has_global=True 表示拥有全局授权，可见全部组（含未分组资产）；
    否则 group_ids 为授权子树内可见/可写的组 id 集合。
    """

    has_global: bool
    group_ids: frozenset[int] = field(default_factory=frozenset)

    def allows(self, asset_group_id: int | None) -> bool:
        if self.has_global:
            return True
        if asset_group_id is None:
            return False
        return int(asset_group_id) in self.group_ids


async def resolve_scope(user_id: int, *operation_types: str) -> Scope:
    """把用户的组级授权解析为可见/可写范围。

    任一操作存在全局授权即视为全局；否则合并各操作的授权子树。
    用于列表过滤与批量逐目标校验。
    """
    for op in operation_types:
        if await users_repo.user_has_global_permission(user_id, op):
            return Scope(has_global=True)
    ids = await asset_repo.list_visible_group_ids(user_id, list(operation_types))
    return Scope(has_global=False, group_ids=frozenset(ids))


# ---------------------------------------------------------------------------
# 速率限制（内存滑动窗口 —— 足够应对登录场景）
# ---------------------------------------------------------------------------


class LoginRateLimiter:
    """登录限速：IP + 用户名双维度滑动窗口，失败累计并锁定账号。

    安全语义（第十轮整改）：
    - IP 维度：每分钟最多 `max_per_ip` 次失败，防止单 IP 扫多个账号；
    - 用户名维度：每窗口最多 5 次失败，达到后锁定 15 分钟，防止慢速爆破；
    - 只有失败才计数，成功登录清除该用户名计数；
    - 使用 `request.client.host`，不信任 X-Forwarded-For。
    """

    def __init__(
        self,
        max_per_ip_per_minute: int,
        max_per_user_per_minute: int = 5,
        lock_seconds: int = 900,
    ) -> None:
        self._max_ip = max_per_ip_per_minute
        self._max_user = max_per_user_per_minute
        self._lock_seconds = lock_seconds
        self._ip_windows: dict[str, list[float]] = {}
        self._user_windows: dict[str, list[float]] = {}
        self._locked: dict[str, float] = {}

    def _window(self, store: dict[str, list[float]], key: str, now: float) -> list[float]:
        cutoff = now - 60.0
        window = store.setdefault(key, [])
        while window and window[0] < cutoff:
            window.pop(0)
        return window

    def check(self, ip: str, username: str = "") -> tuple[bool, int]:
        """返回 (是否允许, 建议等待秒数)。不计数，计数在 record_failure。"""
        now = time.monotonic()
        locked_until = self._locked.get(username)
        if locked_until is not None:
            if locked_until > now:
                return False, int(locked_until - now) + 1
            self._locked.pop(username, None)
        if len(self._window(self._ip_windows, ip, now)) >= self._max_ip:
            return False, 60
        if username and len(self._window(self._user_windows, username, now)) >= self._max_user:
            return False, 60
        return True, 0

    def record_failure(self, ip: str, username: str = "") -> None:
        now = time.monotonic()
        self._window(self._ip_windows, ip, now).append(now)
        if username:
            window = self._window(self._user_windows, username, now)
            window.append(now)
            if len(window) >= self._max_user:
                self._locked[username] = now + self._lock_seconds

    def reset(self, username: str = "") -> None:
        """登录成功后清除该用户名的失败计数与锁定。"""
        if username:
            self._user_windows.pop(username, None)
            self._locked.pop(username, None)


_rate_limiter: LoginRateLimiter | None = None


def get_rate_limiter() -> LoginRateLimiter:
    global _rate_limiter
    if _rate_limiter is None:
        settings = get_settings()
        _rate_limiter = LoginRateLimiter(settings.login_rate_limit_per_ip_per_minute)
    return _rate_limiter
