"""历史数据保留清理集成测试（需要真实 PostgreSQL）。

使用 1900 年的测试数据 + 100 年保留期：只会删除测试自己插入的行，
不会影响库中任何真实/近期数据。
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.config import reset_settings_for_testing
from app.db.pool import close_pool, create_pool
from app.services import retention_service

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.integration


async def _connect_or_skip() -> asyncpg.Connection:
    dsn = os.environ.get("POSTGRES_DSN", "")
    try:
        return await asyncpg.connect(dsn, timeout=3.0)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL unavailable ({type(exc).__name__}) — environment limitation")


async def test_retention_cleanup_deletes_only_expired_rows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    conn = await _connect_or_skip()
    try:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY id LIMIT 1")
    finally:
        await conn.close()
    if user_id is None:
        pytest.skip("需要至少一个用户才能验证历史清理")

    monkeypatch.setenv("RETENTION_JOB_DAYS", "36500")
    monkeypatch.setenv("RETENTION_JOB_MAX_ROWS", "0")
    monkeypatch.setenv("RETENTION_AUDIT_DAYS", "36500")
    monkeypatch.setenv("RETENTION_AUDIT_MAX_ROWS", "0")
    monkeypatch.setenv("RETENTION_CLEANUP_INTERVAL_HOURS", "24")
    monkeypatch.setenv("TERMINAL_RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setenv("TERMINAL_RECORDINGS_QUOTA_BYTES", "0")
    reset_settings_for_testing()

    old_ts = datetime(1900, 1, 1, tzinfo=UTC)
    conn = await asyncpg.connect(os.environ["POSTGRES_DSN"], timeout=5.0)
    old_job_id: int
    recent_job_id: int
    old_audit_id: int
    try:
        old_job_id = int(
            await conn.fetchval(
                """
                INSERT INTO job_executions
                    (user_id, job_type, targets_selected, execution_strategy, status, created_at)
                VALUES ($1, 'bulk_command', '[]'::jsonb, 'parallel', 'success', $2)
                RETURNING id
                """,
                int(user_id),
                old_ts,
            )
        )
        recent_job_id = int(
            await conn.fetchval(
                """
                INSERT INTO job_executions
                    (user_id, job_type, targets_selected, execution_strategy, status)
                VALUES ($1, 'bulk_command', '[]'::jsonb, 'parallel', 'success')
                RETURNING id
                """,
                int(user_id),
            )
        )
        old_audit_id = int(
            await conn.fetchval(
                """
                INSERT INTO audit_logs (trace_id, action, object_type, result, created_at)
                VALUES ($1, 'retention.test', 'system', 'success', $2)
                RETURNING id
                """,
                uuid.uuid4(),
                old_ts,
            )
        )
    finally:
        await conn.close()

    await create_pool()
    try:
        result = await retention_service.run_maintenance_once()
        assert result["deleted_job_executions"] >= 1
        assert result["deleted_audit_logs"] >= 1

        conn = await asyncpg.connect(os.environ["POSTGRES_DSN"], timeout=5.0)
        try:
            assert await conn.fetchval("SELECT id FROM job_executions WHERE id = $1", old_job_id) is None
            assert await conn.fetchval("SELECT id FROM job_executions WHERE id = $1", recent_job_id) is not None
            assert await conn.fetchval("SELECT id FROM audit_logs WHERE id = $1", old_audit_id) is None
        finally:
            await conn.close()
    finally:
        # 清理本次测试插入的近期作业，避免污染数据库
        conn = await asyncpg.connect(os.environ["POSTGRES_DSN"], timeout=5.0)
        try:
            await conn.execute("DELETE FROM job_executions WHERE id = ANY($1)", [old_job_id, recent_job_id])
        finally:
            await conn.close()
        await close_pool()
