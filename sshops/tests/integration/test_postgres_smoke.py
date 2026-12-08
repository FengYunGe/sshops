"""PostgreSQL 集成冒烟测试。

需要真实 PostgreSQL 实例（POSTGRES_DSN 指向已执行 `alembic upgrade head` 的库）。
当前开发环境无 PostgreSQL，测试会以明确原因跳过，而不是伪造通过。
"""

from __future__ import annotations

import os

import asyncpg
import pytest

pytestmark = pytest.mark.integration

EXPECTED_TABLES = {
    "users",
    "roles",
    "user_roles",
    "role_asset_group_permissions",
    "refresh_tokens",
    "audit_logs",
    "asset_groups",
    "vendor_profiles",
    "assets",
    "asset_relations",
    "asset_versions",
    "credentials",
    "ssh_sessions",
    "command_rules",
    "command_logs",
    "script_library",
    "script_versions",
    "job_executions",
    "job_execution_targets",
    "scheduled_jobs",
}


async def test_schema_tables_exist() -> None:
    dsn = os.environ.get("POSTGRES_DSN", "")
    try:
        conn = await asyncpg.connect(dsn, timeout=3.0)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL unavailable ({type(exc).__name__}) — environment limitation")

    try:
        rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    finally:
        await conn.close()

    existing = {row["tablename"] for row in rows}
    missing = EXPECTED_TABLES - existing
    assert not missing, f"缺少表（迁移未执行？）: {sorted(missing)}"
