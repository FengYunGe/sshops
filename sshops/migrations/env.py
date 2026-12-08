"""Alembic 环境配置。

- 从 app.config 加载 POSTGRES_DSN（覆盖 alembic.ini 的占位值）
- 业务代码禁止使用 SQLAlchemy ORM，但 Alembic 自身依赖 SQLAlchemy，
  这是允许的（ADR-002 已说明）。
"""

from __future__ import annotations

import asyncio
import os
import sys
from logging.config import fileConfig
from pathlib import Path
from typing import TYPE_CHECKING, Any

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

# 让 Alembic 能 import app 包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


config = context.config

# Alembic 自己的日志配置
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 从环境变量读取 DSN（优先）；回退到 alembic.ini
dsn = os.environ.get("POSTGRES_DSN") or config.get_main_option("sqlalchemy.url")
if not dsn or "placeholder" in dsn:
    # 尝试走 app.config
    try:
        from app.config import get_settings

        dsn = get_settings().postgres_dsn
    except Exception:  # noqa: BLE001
        pass

if dsn:
    config.set_main_option("sqlalchemy.url", dsn)


# 自动生成迁移用的 metadata（我们不用 SQLAlchemy ORM 模型，所以置 None）
# 迁移版本文件里直接手写 CREATE TABLE SQL
target_metadata = None


def run_migrations_offline() -> None:
    """离线迁移：生成 SQL 脚本，不实际连接数据库。"""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _to_asyncpg_url(url: str) -> str:
    """把同步 PostgreSQL URL 转成 SQLAlchemy asyncpg 方言 URL。

    项目只允许 asyncpg 作为数据库驱动（ADR-002），因此迁移也复用该驱动，
    不额外引入 psycopg/psycopg2。
    """
    if url.startswith("postgresql+asyncpg://"):
        return url
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    return url


def _do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async_migrations() -> None:
    url = config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("POSTGRES_DSN is required for online migration")
    config.set_main_option("sqlalchemy.url", _to_asyncpg_url(url))

    section: dict[str, Any] = config.get_section(config.config_ini_section, {})
    connectable = async_engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    try:
        async with connectable.connect() as connection:
            await connection.run_sync(_do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """在线迁移：通过 asyncpg 异步驱动实际连接 PostgreSQL 执行。"""
    asyncio.run(_run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
