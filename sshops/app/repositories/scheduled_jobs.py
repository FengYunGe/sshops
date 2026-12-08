"""Scheduled Jobs Repository —— 纯参数化 SQL。"""

from __future__ import annotations

import logging
from typing import Any

from ..db.pool import get_pool

logger = logging.getLogger("sshops.repositories.scheduled_jobs")


_SELECT_COLS = """
    id, user_id, name, description, job_type, command, script_id, parameters,
    target_selector, cron_expression, timezone, overlap_policy, retry_count,
    retry_backoff_base, retry_jitter, enabled, next_run_at, last_run_at,
    failure_threshold, consecutive_failures, created_at, updated_at
"""


async def create_scheduled_job(
    *,
    user_id: int,
    name: str,
    job_type: str,
    command: str | None = None,
    script_id: int | None = None,
    parameters: dict[str, Any] | None = None,
    target_selector: dict[str, Any],
    cron_expression: str,
    timezone: str = "UTC",
    overlap_policy: str = "skip",
    retry_count: int = 0,
    retry_backoff_base: float = 1.0,
    retry_jitter: float = 0.0,
    webhook_url: str | None = None,
    failure_threshold: int = 0,
    enabled: bool = True,
    connection: Any = None,
) -> Any:
    sql = f"""
        INSERT INTO scheduled_jobs (
            user_id, name, description, job_type, command, script_id,
            parameters, target_selector, cron_expression, timezone,
            overlap_policy, retry_count, retry_backoff_base, retry_jitter,
            webhook_url, failure_threshold, enabled
        )
        VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9,$10,$11,$12,$13,$14,$15,$16,$17)
        RETURNING {_SELECT_COLS}
    """
    pool = get_pool()
    conn = connection or await pool.acquire()
    try:
        return await conn.fetchrow(
            sql,
            user_id,
            name,
            None,
            job_type,
            command,
            script_id,
            parameters or {},
            target_selector,
            cron_expression,
            timezone,
            overlap_policy,
            retry_count,
            retry_backoff_base,
            retry_jitter,
            webhook_url,
            failure_threshold,
            enabled,
        )
    finally:
        if connection is None:
            await pool.release(conn)


async def list_scheduled_jobs(
    *,
    enabled_only: bool = False,
    limit: int = 100,
    offset: int = 0,
    user_id: int | None = None,
) -> list[Any]:
    conditions: list[str] = ["deleted_at IS NULL"]
    args: list[Any] = []
    if enabled_only:
        conditions.append("enabled = TRUE")
    if user_id is not None:
        args.append(user_id)
        conditions.append(f"user_id = ${len(args)}")
    where = f"WHERE {' AND '.join(conditions)}"
    limit_idx = len(args) + 1
    sql = f"""
        SELECT {_SELECT_COLS} FROM scheduled_jobs
        {where}
        ORDER BY id DESC
        LIMIT ${limit_idx} OFFSET ${limit_idx + 1}
    """
    args.extend([limit, offset])
    conn = await get_pool().acquire()
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await get_pool().release(conn)


async def get_scheduled_job(job_id: int) -> Any:
    return await get_pool().fetchrow(
        f"SELECT {_SELECT_COLS} FROM scheduled_jobs WHERE id = $1 AND deleted_at IS NULL",
        job_id,
    )


async def get_enabled_scheduled_jobs() -> list[Any]:
    """获取所有 enabled 的定时作业（用于 scheduler 启动时从 DB 重新加载）。"""
    return list(
        await get_pool().fetch(
            f"SELECT {_SELECT_COLS} FROM scheduled_jobs WHERE enabled = TRUE AND deleted_at IS NULL ORDER BY id ASC"
        )
    )


async def update_scheduled_job(job_id: int, **fields: Any) -> Any:
    if not fields:
        return await get_scheduled_job(job_id)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields.keys(), start=1))
    args = list(fields.values()) + [job_id]
    sql = (
        f"UPDATE scheduled_jobs SET {set_clause}, updated_at = NOW() WHERE id = ${len(args)} AND deleted_at IS NULL "
        f"RETURNING {_SELECT_COLS}"
    )
    conn = await get_pool().acquire()
    try:
        return await conn.fetchrow(sql, *args)
    finally:
        await get_pool().release(conn)


async def soft_delete_scheduled_job(job_id: int) -> bool:
    conn = await get_pool().acquire()
    try:
        result = await conn.execute(
            "UPDATE scheduled_jobs SET enabled = FALSE, deleted_at = NOW() WHERE id = $1 AND deleted_at IS NULL",
            job_id,
        )
        return "UPDATE 1" in result
    finally:
        await get_pool().release(conn)


async def update_scheduler_meta(
    job_id: int,
    *,
    next_run_at: Any | None = None,
    last_run_at: Any | None = None,
    consecutive_failures: int | None = None,
) -> None:
    """调度器同步 next_run_at / 重置 consecutive_failures 等元数据。"""
    fields: list[str] = []
    args: list[Any] = []
    idx = 1
    if next_run_at is not None:
        fields.append(f"next_run_at = ${idx}")
        args.append(next_run_at)
        idx += 1
    if last_run_at is not None:
        fields.append(f"last_run_at = ${idx}")
        args.append(last_run_at)
        idx += 1
    if consecutive_failures is not None:
        fields.append(f"consecutive_failures = ${idx}")
        args.append(consecutive_failures)
        idx += 1
    if not fields:
        return
    args.append(job_id)
    sql = f"UPDATE scheduled_jobs SET {', '.join(fields)}, updated_at = NOW() WHERE id = ${len(args)}"
    conn = await get_pool().acquire()
    try:
        await conn.execute(sql, *args)
    finally:
        await get_pool().release(conn)
