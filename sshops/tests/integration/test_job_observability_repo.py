"""作业可观测性仓储层集成测试（需要真实 PostgreSQL）。

覆盖：
1. error_class / attempts 持久化，以及 unreachable_count 作为 failed 子集的对账；
2. (user_id, idempotency_key) 部分唯一索引：重复提交返回既有作业、不重复写目标行；
3. 启动对账在重算四类计数时同步重算 unreachable_count。

测试自行创建数据并在 finally 清理；缺少用户/资产时明确 skip。
"""

from __future__ import annotations

import os
import uuid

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


async def _fixtures() -> tuple[int, dict] | None:
    conn = await _connect_or_skip()
    try:
        user_id = await conn.fetchval("SELECT id FROM users ORDER BY id LIMIT 1")
        asset = await conn.fetchrow("SELECT id, name FROM assets WHERE deleted_at IS NULL ORDER BY id LIMIT 1")
    finally:
        await conn.close()
    if user_id is None or asset is None:
        return None
    return int(user_id), {
        "asset_id": int(asset["id"]),
        "asset_name": asset["name"],
        "protocol": "ssh",
        "allow_telnet": False,
    }


async def _cleanup(job_ids: list[int]) -> None:
    if not job_ids:
        return
    conn = await asyncpg.connect(os.environ["POSTGRES_DSN"], timeout=5.0)
    try:
        await conn.execute("DELETE FROM job_executions WHERE id = ANY($1)", job_ids)
    finally:
        await conn.close()


async def test_target_error_class_attempts_and_unreachable_count() -> None:
    fixtures = await _fixtures()
    if fixtures is None:
        pytest.skip("需要至少一个用户和一个资产才能验证作业仓储")
    user_id, target = fixtures

    job_id: int | None = None
    await create_pool()
    try:
        job = await job_repo.create_job_execution_with_targets(
            target_rows=[target],
            user_id=user_id,
            job_type="bulk_command",
            command="uptime",
            targets_selected=[target],
            execution_strategy="parallel",
        )
        job_id = int(job["id"])

        targets = await job_repo.list_job_execution_targets(job_id)
        target_id = int(targets[0]["id"])

        # 模拟连接失败：两次尝试后判定不可达
        await job_repo.update_job_target_result(
            target_id,
            status="failed",
            error_reason="connection_error:OSError",
            error_class="unreachable",
            attempts=2,
        )

        row = await job_repo.get_job_execution(job_id)
        assert int(row["failed_count"]) == 1
        assert int(row["unreachable_count"]) == 1, "不可达必须同时计入 failed 与 unreachable 子集"
        basis = sum(int(row[key]) for key in ("success_count", "failed_count", "skipped_count", "blocked_count"))
        assert basis == int(row["total_targets"])

        after = await job_repo.list_job_execution_targets(job_id)
        assert after[0]["error_class"] == "unreachable"
        assert int(after[0]["attempts"]) == 2

        counts = await job_repo.get_job_target_counts(job_id)
        assert counts is not None
        assert counts["failed"] == 1
        assert counts["unreachable"] == 1
    finally:
        await close_pool()
        if job_id is not None:
            await _cleanup([job_id])


async def test_idempotency_key_returns_existing_job_without_duplicate_targets() -> None:
    fixtures = await _fixtures()
    if fixtures is None:
        pytest.skip("需要至少一个用户和一个资产才能验证作业仓储")
    user_id, target = fixtures

    key = f"repo-test-{uuid.uuid4()}"
    other_key = f"{key}-other"
    job_ids: list[int] = []
    await create_pool()
    try:
        job1, created1 = await job_repo.create_job_execution_with_targets_idempotent(
            target_rows=[target],
            idempotency_key=key,
            user_id=user_id,
            job_type="bulk_command",
            command="uptime",
            targets_selected=[target],
            execution_strategy="parallel",
        )
        assert created1 is True
        job_ids.append(int(job1["id"]))

        # 同一用户同一键重复提交：返回既有作业，不重复写目标行
        job2, created2 = await job_repo.create_job_execution_with_targets_idempotent(
            target_rows=[target],
            idempotency_key=key,
            user_id=user_id,
            job_type="bulk_command",
            command="uptime",
            targets_selected=[target],
            execution_strategy="parallel",
        )
        assert created2 is False
        assert int(job2["id"]) == int(job1["id"])

        targets = await job_repo.list_job_execution_targets(int(job1["id"]))
        assert len(targets) == 1, "重复提交不得重复插入目标行"

        # 不同键 → 新作业
        job3, created3 = await job_repo.create_job_execution_with_targets_idempotent(
            target_rows=[target],
            idempotency_key=other_key,
            user_id=user_id,
            job_type="bulk_command",
            command="uptime",
            targets_selected=[target],
            execution_strategy="parallel",
        )
        assert created3 is True
        assert int(job3["id"]) != int(job1["id"])
        job_ids.append(int(job3["id"]))
    finally:
        await close_pool()
        await _cleanup(job_ids)


async def test_recovery_recomputes_unreachable_count() -> None:
    """kill -9 后对账：四类计数与 unreachable 子集必须同时与目标行一致。"""
    fixtures = await _fixtures()
    if fixtures is None:
        pytest.skip("需要至少一个用户和一个资产才能验证启动对账")
    user_id, target = fixtures

    role = "qa-recovery-unreachable"
    job_id: int | None = None
    await create_pool()
    try:
        job = await job_repo.create_job_execution_with_targets(
            target_rows=[target],
            user_id=user_id,
            job_type="bulk_command",
            command="uptime",
            targets_selected=[target],
            execution_strategy="parallel",
            executor_role=role,
        )
        job_id = int(job["id"])

        targets = await job_repo.list_job_execution_targets(job_id)
        await job_repo.update_job_target_result(
            int(targets[0]["id"]),
            status="failed",
            error_reason="connection_error:OSError",
            error_class="unreachable",
            attempts=2,
        )
        # 模拟进程仍显示 running（崩溃前未写终态）
        await job_repo.update_job_execution(job_id, status="running")

        rows = await job_repo.recover_stale_running_jobs(executor_role=role)
        assert any(int(r["id"]) == job_id for r in rows)

        detail = await job_repo.get_job_execution(job_id)
        assert detail["status"] == "interrupted"
        assert int(detail["failed_count"]) == 1
        assert int(detail["unreachable_count"]) == 1
        basis = sum(int(detail[key]) for key in ("success_count", "failed_count", "skipped_count", "blocked_count"))
        assert basis == int(detail["total_targets"])
    finally:
        await close_pool()
        if job_id is not None:
            await _cleanup([job_id])


async def test_finalize_stuck_job_writes_consistent_terminal_state() -> None:
    """看门狗兜底：父作业卡在 running 时必须能强制写入终态且计数一致。"""
    fixtures = await _fixtures()
    if fixtures is None:
        pytest.skip("需要至少一个用户和一个资产才能验证看门狗兜底")
    user_id, target = fixtures

    job_id: int | None = None
    await create_pool()
    try:
        job = await job_repo.create_job_execution_with_targets(
            target_rows=[target],
            user_id=user_id,
            job_type="bulk_command",
            command="sleep 999",
            targets_selected=[target],
            execution_strategy="parallel",
        )
        job_id = int(job["id"])
        targets = await job_repo.list_job_execution_targets(job_id)
        await job_repo.update_job_target_result(
            int(targets[0]["id"]),
            status="failed",
            error_reason="connection_error:OSError",
            error_class="unreachable",
            attempts=2,
        )
        await job_repo.update_job_execution(job_id, status="running")

        assert await job_repo.finalize_stuck_job(job_id, status="failed") is True

        detail = await job_repo.get_job_execution(job_id)
        assert detail["status"] == "failed"
        assert int(detail["failed_count"]) == 1
        assert int(detail["unreachable_count"]) == 1
        assert detail["finished_at"] is not None
        basis = sum(int(detail[key]) for key in ("success_count", "failed_count", "skipped_count", "blocked_count"))
        assert basis == int(detail["total_targets"])

        # 已终态的作业不能被重复强制改写
        assert await job_repo.finalize_stuck_job(job_id, status="failed") is False
    finally:
        await close_pool()
        if job_id is not None:
            await _cleanup([job_id])
