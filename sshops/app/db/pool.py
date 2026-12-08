"""asyncpg 数据库连接池管理。

提供全局 Pool 单例，在 FastAPI lifespan 中初始化和关闭。
所有业务 Repository 通过 get_pool() 获取。
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import asyncpg

from ..config import get_settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

logger = logging.getLogger("sshops.db.pool")


# ---------------------------------------------------------------------------
# 单例 Pool
# ---------------------------------------------------------------------------

_pool: asyncpg.Pool | None = None
_pool_lock = asyncio.Lock()


async def _init_connection(conn: asyncpg.Connection) -> None:
    """为每条新连接注册 JSON/JSONB 编解码器。

    asyncpg 默认把 json/jsonb 当字符串，不接受 dict/list；
    注册后 Repository 可直接传 Python 对象，读取时也自动反序列化。
    """

    def encode(value: object) -> str:
        # default=str 兼容 datetime / IPv4Address / UUID 等快照字段
        return json.dumps(value, ensure_ascii=False, default=str)

    for type_name in ("json", "jsonb"):
        await conn.set_type_codec(
            type_name,
            schema="pg_catalog",
            encoder=encode,
            decoder=json.loads,
            format="text",
        )


async def create_pool() -> asyncpg.Pool:
    """根据当前配置创建连接池。幂等：重复调用返回同一个 pool。"""
    global _pool
    async with _pool_lock:
        if _pool is not None:
            return _pool
        settings = get_settings()
        logger.info(
            "Creating PostgreSQL connection pool",
            extra={
                "db": settings.postgres_dsn.split("@")[-1] if "@" in settings.postgres_dsn else "unknown",
                "min": settings.db_pool_min,
                "max": settings.db_pool_max,
            },
        )
        # statement_timeout：防止慢查询/锁等待长期占住连接（0 = 不限制）
        server_settings: dict[str, str] = {"application_name": "sshops"}
        if settings.db_statement_timeout_ms > 0:
            server_settings["statement_timeout"] = str(settings.db_statement_timeout_ms)
        pool = await asyncpg.create_pool(
            settings.postgres_dsn,
            min_size=settings.db_pool_min,
            max_size=settings.db_pool_max,
            server_settings=server_settings,
            timeout=30.0,
            statement_cache_size=1000,
            # 定期回收空闲连接：数据库重启/网络设备 idle timeout 后，
            # 池中"看起来可用"的连接可能已半开，主动轮换可减少首次请求失败。
            max_inactive_connection_lifetime=300.0,
            init=_init_connection,
        )
        _pool = pool
        return pool


async def close_pool() -> None:
    """关闭连接池。应用关闭时调用。"""
    global _pool
    if _pool is not None:
        logger.info("Closing PostgreSQL connection pool")
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool:
    """获取连接池。若未初始化抛 RuntimeError。"""
    if _pool is None:
        raise RuntimeError("Database pool is not initialized. Call create_pool() first (e.g. in FastAPI lifespan).")
    return _pool


def is_pool_initialized() -> bool:
    return _pool is not None


# ---------------------------------------------------------------------------
# 便捷上下文
# ---------------------------------------------------------------------------


@asynccontextmanager
async def acquire_connection() -> AsyncIterator[asyncpg.Connection]:
    """获取单条连接的 async context manager。"""
    pool = get_pool()
    async with pool.acquire() as conn:
        yield conn


@asynccontextmanager
async def transaction() -> AsyncIterator[asyncpg.Connection]:
    """在连接池上开启一个事务（若调用方未嵌套事务）。"""
    pool = get_pool()
    async with pool.acquire() as conn, conn.transaction():
        yield conn


# ---------------------------------------------------------------------------
# 健康检查
# ---------------------------------------------------------------------------


async def check_connection() -> bool:
    """检查数据库连接是否可用。用于 /health/ready。"""
    global _pool
    if _pool is None:
        return False
    try:
        async with _pool.acquire() as conn:
            result = await conn.fetchval("SELECT 1")
            return bool(result is not None and result == 1)
    except Exception:
        logger.exception("Database health check failed")
        return False
