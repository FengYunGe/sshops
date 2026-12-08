"""Refresh Token Repository —— 持久化 Refresh Token 用于撤销、轮换和重放检测。"""

from __future__ import annotations

import hashlib
import secrets
from typing import TYPE_CHECKING, Final

from ..db.pool import get_pool

if TYPE_CHECKING:
    import asyncpg

logger = __import__("logging").getLogger("sshops.repositories.refresh_tokens")


SHA256_PREFIX: Final[str] = "sha256:"


def _hash_token(token: str) -> str:
    """对 Refresh Token 做 SHA256，存哈希不存原文。"""
    h = hashlib.sha256(token.encode()).hexdigest()
    return f"{SHA256_PREFIX}{h}"


def generate_refresh_token() -> tuple[str, str]:
    """生成新 token 和其哈希。返回 (raw_token, token_hash)。"""
    raw = secrets.token_urlsafe(64)
    return raw, _hash_token(raw)


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


async def create_refresh_token(
    user_id: int,
    expires_days: int,
    rotated_from_id: int | None = None,
    *,
    connection: asyncpg.Connection | None = None,
) -> tuple[str, asyncpg.Record]:
    """创建新 Refresh Token。返回 (raw_token, db_record)。"""
    raw, token_hash = generate_refresh_token()
    pool = get_pool()
    sql = """
        INSERT INTO refresh_tokens (user_id, token_hash, expires_at, rotated_from_id)
        VALUES ($1, $2, NOW() + ($3 * INTERVAL '1 day'), $4)
        RETURNING id, user_id, token_hash, expires_at, revoked_at, created_at
    """
    if connection is not None:
        record = await connection.fetchrow(sql, user_id, token_hash, expires_days, rotated_from_id)
    else:
        async with pool.acquire() as conn:
            record = await conn.fetchrow(sql, user_id, token_hash, expires_days, rotated_from_id)
    return raw, record


async def get_refresh_token(raw_token: str) -> asyncpg.Record | None:
    """根据 raw token 查数据库记录（先哈希再查）。"""
    token_hash = _hash_token(raw_token)
    pool = get_pool()
    sql = "SELECT * FROM refresh_tokens WHERE token_hash = $1"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, token_hash)


async def mark_used(token_id: int) -> None:
    pool = get_pool()
    sql = "UPDATE refresh_tokens SET last_used_at = NOW() WHERE id = $1"
    async with pool.acquire() as conn:
        await conn.execute(sql, token_id)


async def revoke_token(token_id: int, *, connection: asyncpg.Connection | None = None) -> None:
    pool = get_pool()
    sql = "UPDATE refresh_tokens SET revoked_at = NOW() WHERE id = $1 AND revoked_at IS NULL"
    if connection is not None:
        await connection.execute(sql, token_id)
    else:
        async with pool.acquire() as conn:
            await conn.execute(sql, token_id)


async def revoke_all_for_user(user_id: int) -> None:
    pool = get_pool()
    sql = "UPDATE refresh_tokens SET revoked_at = NOW() WHERE user_id = $1 AND revoked_at IS NULL"
    async with pool.acquire() as conn:
        await conn.execute(sql, user_id)


async def cleanup_expired_tokens() -> int:
    """清理已过期或已撤销的 token。返回删除行数。"""
    pool = get_pool()
    sql = """
        DELETE FROM refresh_tokens
        WHERE (revoked_at IS NOT NULL AND revoked_at < NOW() - INTERVAL '30 days')
           OR (expires_at < NOW() AND revoked_at IS NULL)
        RETURNING id
    """
    async with pool.acquire() as conn:
        rows = await conn.fetch(sql)
    return len(rows)
