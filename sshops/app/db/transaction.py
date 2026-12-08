"""数据库事务辅助 + PostgreSQL advisory lock 封装。

advisory lock 用途：
- Scheduler 多实例防止重复领取同一执行队列项
- Dispatcher 多 worker 幂等领取
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from .pool import get_pool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import asyncpg

logger = logging.getLogger("sshops.db.transaction")


# ---------------------------------------------------------------------------
# Advisory lock
# ---------------------------------------------------------------------------


async def try_advisory_lock(key: int, connection: asyncpg.Connection | None = None) -> bool:
    """尝试获取 PostgreSQL advisory lock（会话级）。

    返回 True 表示成功获取；False 表示已被其他会话持有。
    不阻塞；立即返回。
    """
    if connection is None:
        pool = get_pool()
        async with pool.acquire() as conn:
            result = await conn.fetchval("SELECT pg_try_advisory_lock($1)", key)
            return bool(result)
    result = await connection.fetchval("SELECT pg_try_advisory_lock($1)", key)
    return bool(result)


async def release_advisory_lock(key: int, connection: asyncpg.Connection | None = None) -> None:
    """释放 advisory lock。"""
    if connection is None:
        pool = get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT pg_advisory_unlock($1)", key)
            return
    await connection.fetchval("SELECT pg_advisory_unlock($1)", key)


async def try_advisory_lock_named(name: str) -> bool:
    """以字符串命名获取 advisory lock（用 hash 转 int）。"""
    key = _name_to_lock_key(name)
    return await try_advisory_lock(key)


async def release_advisory_lock_named(name: str) -> None:
    key = _name_to_lock_key(name)
    await release_advisory_lock(key)


def _name_to_lock_key(name: str) -> int:
    """把任意字符串映射到 64 位正整数作为 advisory lock key。"""
    # 用 hash 取模，保持足够离散
    import hashlib

    h = int(hashlib.sha256(name.encode()).hexdigest(), 16)
    return h % (2**62)


# ---------------------------------------------------------------------------
# 事务 + retry
# ---------------------------------------------------------------------------


@asynccontextmanager
async def transaction_with_retry(
    max_retries: int = 3,
    backoff_base: float = 0.1,
    isolation: str = "read_committed",
) -> AsyncIterator[asyncpg.Connection]:
    """开启事务并提供简单重试（针对序列化失败等瞬态错误）。

    注意：asyncpg 的 transaction() 已自动处理 read_committed 下的 retry；
    本函数额外用于 repeatable_read / serializable 隔离级别。
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            pool = get_pool()
            async with pool.acquire() as conn:
                if isolation != "read_committed":
                    await conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
                async with conn.transaction():
                    yield conn
                    return  # 成功后退出，不再 retry
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning(
                "Transaction attempt %d failed: %s",
                attempt,
                exc,
                extra={"isolation": isolation},
            )
            if attempt >= max_retries:
                break
            await asyncio.sleep(backoff_base * (2 ** (attempt - 1)))
    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# FOR UPDATE SKIP LOCKED 领取辅助
# ---------------------------------------------------------------------------


async def fetch_one_skip_locked(
    sql: str,
    params: tuple[object, ...],
    *,
    connection: asyncpg.Connection | None = None,
) -> asyncpg.Record | None:
    """执行 FOR UPDATE SKIP LOCKED 查询，一行独占领取。

    典型用法：从执行队列领取下一个待执行项：
        SELECT ... FROM job_executions
        WHERE status = 'pending' AND ...
        ORDER BY ...
        LIMIT 1
        FOR UPDATE SKIP LOCKED
    """
    if connection is not None:
        return await connection.fetchrow(sql, *params)
    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        return await conn.fetchrow(sql, *params)


# ---------------------------------------------------------------------------
# 常用 advisory lock key（集中管理）
# ---------------------------------------------------------------------------

ADVISORY_KEYS = {
    "scheduler_dispatcher": 1000001,
    "job_execution_dispatch": lambda job_id: 2000000 + int(job_id) % 1000000,
    "credential_encrypt_rotate": 3000001,
}
