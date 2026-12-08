"""作业仓储完整性集成测试（需要真实 PostgreSQL）。

覆盖：
1. job_execution 与目标行原子创建（不会出现 total_targets=0 的孤儿）；
2. 目标结果重复上报幂等（父作业计数不会超过 total_targets）。

测试自行创建数据并在 finally 清理，不依赖预置业务数据；
缺少用户/资产时明确 skip，而不是伪造通过。
"""

from __future__ import annotations

import os

import asyncpg
import pytest

from app.db.pool import close_pool, create_pool
from app.repositories import bulk_jobs as job_repo

pytestmark = pytest.mark.integration


async def _connect_or_skip() -> asyncpg.Connection:
    dsn = os.environ.get("POSTGRES_DSN", "")
    try:
        return await asyncpg.connect(dsn, timeout=3.0)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL unavailable ({type(exc).__name__}) — environment limitation")


async def test_atomic_creation_and_idempotent_target_update() -> None:
    conn = await _connect_or_skip()
    try:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY id LIMIT 1")
        asset = await conn.fetchrow("SELECT id, name FROM assets WHERE deleted_at IS NULL ORDER BY id LIMIT 1")
    finally:
        await conn.close()

    if user_id is None or asset is None:
        pytest.skip("需要至少一个用户和一个资产才能验证作业仓储（测试库未预置业务数据）")

    job_id: int | None = None
    await create_pool()
    try:
        target = {
            "asset_id": int(asset["id"]),
            "asset_name": asset["name"],
            "protocol": "ssh",
            "allow_telnet": False,
        }
        job = await job_repo.create_job_execution_with_targets(
            target_rows=[target],
            user_id=int(user_id),
            job_type="bulk_command",
            command="true",
            targets_selected=[target],
            execution_strategy="parallel",
        )
        job_id = int(job["id"])

        detail = await job_repo.get_job_execution(job_id)
        assert detail is not None
        assert int(detail["total_targets"]) == 1, "原子创建必须同时写入目标行"

        targets = await job_repo.list_job_execution_targets(job_id)
        assert len(targets) == 1
        target_id = int(targets[0]["id"])

        await job_repo.update_job_target_result(target_id, status="success", exit_code=0, stdout="ok")
        # 重复上报：状态与计数都必须保持首次结果
        await job_repo.update_job_target_result(target_id, status="failed", exit_code=1, stderr="duplicate")

        row = await job_repo.get_job_execution(job_id)
        assert int(row["success_count"]) == 1
        assert int(row["failed_count"]) == 0

        after = await job_repo.list_job_execution_targets(job_id)
        assert after[0]["status"] == "success"
        assert after[0]["exit_code"] == 0

        assert await job_repo.get_job_status(job_id) == "pending"
    finally:
        await close_pool()
        if job_id is not None:
            cleanup = await asyncpg.connect(os.environ["POSTGRES_DSN"], timeout=5.0)
            try:
                await cleanup.execute("DELETE FROM job_executions WHERE id = $1", job_id)
            finally:
                await cleanup.close()


async def test_recovery_recomputes_parent_counts() -> None:
    """kill -9 后启动对账：状态与四类计数必须同时一致。"""
    conn = await _connect_or_skip()
    try:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY id LIMIT 1")
        asset = await conn.fetchrow("SELECT id, name FROM assets WHERE deleted_at IS NULL ORDER BY id LIMIT 1")
    finally:
        await conn.close()

    if user_id is None or asset is None:
        pytest.skip("需要至少一个用户和一个资产才能验证启动对账")

    role = "qa-recovery-role"
    job_id: int | None = None
    await create_pool()
    try:
        target = {
            "asset_id": int(asset["id"]),
            "asset_name": asset["name"],
            "protocol": "ssh",
            "allow_telnet": False,
        }
        job = await job_repo.create_job_execution_with_targets(
            target_rows=[target],
            user_id=int(user_id),
            job_type="bulk_command",
            command="sleep 999",
            targets_selected=[target],
            execution_strategy="parallel",
            executor_role=role,
        )
        job_id = int(job["id"])
        # 模拟执行中崩溃：作业 running，目标仍 pending
        await job_repo.update_job_execution(job_id, status="running")

        rows = await job_repo.recover_stale_running_jobs(executor_role=role)
        assert any(int(r["id"]) == job_id for r in rows)

        detail = await job_repo.get_job_execution(job_id)
        assert detail["status"] == "interrupted"
        assert detail["finished_at"] is not None
        assert int(detail["skipped_count"]) == 1
        assert int(detail["success_count"]) == 0
        assert int(detail["failed_count"]) == 0

        targets = await job_repo.list_job_execution_targets(job_id)
        assert targets[0]["status"] == "skipped"
        assert targets[0]["error_reason"] == "server_restarted"
    finally:
        await close_pool()
        if job_id is not None:
            cleanup = await asyncpg.connect(os.environ["POSTGRES_DSN"], timeout=5.0)
            try:
                await cleanup.execute("DELETE FROM job_executions WHERE id = $1", job_id)
            finally:
                await cleanup.close()
