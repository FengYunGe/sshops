"""Access Token（jti）撤销表访问。

登出是显式动作，但 access token 是无状态的；用 jti 黑名单在 TTL 内立即失效。
表只在登出时写入，鉴权时一次主键查询，过期记录在写入时顺带清理。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..db.pool import get_pool

if TYPE_CHECKING:
    from datetime import datetime


async def revoke_access_token(jti: str, expires_at: datetime) -> None:
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM revoked_access_tokens WHERE expires_at < NOW()")
        await conn.execute(
            """
            INSERT INTO revoked_access_tokens (jti, expires_at)
            VALUES ($1, $2)
            ON CONFLICT (jti) DO NOTHING
            """,
            jti,
            expires_at,
        )


async def is_access_token_revoked(jti: str) -> bool:
    pool = get_pool()
    sql = "SELECT 1 FROM revoked_access_tokens WHERE jti = $1 AND expires_at > NOW()"
    async with pool.acquire() as conn:
        return await conn.fetchval(sql, jti) is not None
