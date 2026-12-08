"""历史数据保留与磁盘配额维护。

只增不减的表与目录必须有上限，否则长期运行会拖慢查询并占满磁盘：
- `job_executions`（子表 `job_execution_targets` 由外键级联删除）：按时长 + 最大行数清理；
- `audit_logs`：按时长 + 最大行数清理（保留策略属于运维策略，不提供用户删除接口）；
- 终端录制目录：按 mtime 从旧到新清理到配额以内。

并发安全：
- 清理只删除已进入终态（非 pending/running）的作业，不碰正在执行的数据；
- 维护任务通过 PostgreSQL advisory lock 选主，多实例部署时只有一个进程真正执行；
- 所有 SQL 参数化，删除分批进行，避免一次长事务锁表。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any

import asyncpg

from ..config import get_settings
from ..db.pool import acquire_connection

logger = logging.getLogger("sshops.services.retention")

# 维护任务选主锁："SSHM"
_MAINTENANCE_LOCK_KEY = 0x5353484D

# 单批删除行数：控制单条 SQL 的锁持有时间
_DELETE_BATCH_SIZE = 1000
# 单次维护最多执行的批次数，防止异常数据导致无限循环
_MAX_BATCHES = 10_000

_maintenance_task: asyncio.Task[Any] | None = None


def _affected_rows(result: str) -> int:
    """解析 asyncpg execute() 返回的 'DELETE n'。"""
    try:
        return int(result.split()[-1])
    except (IndexError, ValueError):
        return 0


async def _delete_jobs_batched(
    *,
    days: int,
    max_rows: int,
) -> int:
    """分两阶段清理作业历史：先按时长，再按最大行数。返回删除总数。"""
    total = 0
    async with acquire_connection() as conn:
        if days > 0:
            for _ in range(_MAX_BATCHES):
                result = await conn.execute(
                    """
                    DELETE FROM job_executions
                    WHERE id IN (
                        SELECT id FROM job_executions
                        WHERE created_at < NOW() - make_interval(days => $1::int)
                          AND status NOT IN ('pending', 'running')
                        ORDER BY created_at ASC
                        LIMIT $2
                    )
                    """,
                    days,
                    _DELETE_BATCH_SIZE,
                )
                deleted = _affected_rows(result)
                total += deleted
                if deleted < _DELETE_BATCH_SIZE:
                    break

        if max_rows > 0:
            for _ in range(_MAX_BATCHES):
                result = await conn.execute(
                    """
                    DELETE FROM job_executions
                    WHERE id IN (
                        SELECT id FROM job_executions
                        WHERE status NOT IN ('pending', 'running')
                        ORDER BY created_at DESC
                        OFFSET $1
                        LIMIT $2
                    )
                    """,
                    max_rows,
                    _DELETE_BATCH_SIZE,
                )
                deleted = _affected_rows(result)
                total += deleted
                if deleted < _DELETE_BATCH_SIZE:
                    break
    return total


async def _delete_audit_batched(*, days: int, max_rows: int) -> int:
    """分两阶段清理审计历史：先按时长，再按最大行数。返回删除总数。"""
    total = 0
    async with acquire_connection() as conn:
        if days > 0:
            for _ in range(_MAX_BATCHES):
                result = await conn.execute(
                    """
                    DELETE FROM audit_logs
                    WHERE id IN (
                        SELECT id FROM audit_logs
                        WHERE created_at < NOW() - make_interval(days => $1::int)
                        ORDER BY created_at ASC
                        LIMIT $2
                    )
                    """,
                    days,
                    _DELETE_BATCH_SIZE,
                )
                deleted = _affected_rows(result)
                total += deleted
                if deleted < _DELETE_BATCH_SIZE:
                    break

        if max_rows > 0:
            for _ in range(_MAX_BATCHES):
                result = await conn.execute(
                    """
                    DELETE FROM audit_logs
                    WHERE id IN (
                        SELECT id FROM audit_logs
                        ORDER BY id DESC
                        OFFSET $1
                        LIMIT $2
                    )
                    """,
                    max_rows,
                    _DELETE_BATCH_SIZE,
                )
                deleted = _affected_rows(result)
                total += deleted
                if deleted < _DELETE_BATCH_SIZE:
                    break
    return total


# ---------------------------------------------------------------------------
# 录制目录配额
# ---------------------------------------------------------------------------


def _scan_recordings(path: Path) -> list[tuple[float, int, Path]]:
    """扫描录制目录，返回 [(mtime, size, path)]。阻塞 I/O，必须在线程中调用。"""
    if not path.is_dir():
        return []
    entries: list[tuple[float, int, Path]] = []
    for entry in path.rglob("*"):
        try:
            if not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            # 文件在扫描过程中被删除/无权限：跳过，不影响整体配额检查
            continue
        entries.append((stat.st_mtime, stat.st_size, entry))
    return entries


def _usage_from_entries(entries: list[tuple[float, int, Path]], quota: int) -> dict[str, int]:
    return {
        "files": len(entries),
        "bytes": sum(size for _, size, _ in entries),
        "quota_bytes": quota,
    }


async def get_recordings_usage() -> dict[str, int]:
    """只读返回录制目录使用量（指标端点使用）。"""
    settings = get_settings()
    quota = max(0, settings.terminal_recordings_quota_bytes)
    entries = await asyncio.to_thread(_scan_recordings, Path(settings.terminal_recordings_dir))
    return _usage_from_entries(entries, quota)


async def enforce_recordings_quota() -> dict[str, int]:
    """把录制目录清理到配额以内（按 mtime 从旧到新删除）。

    清理到配额的 90%，避免每分钟都触发删除。配额为 0 表示不限制。
    """
    settings = get_settings()
    quota = max(0, settings.terminal_recordings_quota_bytes)
    path = Path(settings.terminal_recordings_dir)
    if quota <= 0:
        usage = await asyncio.to_thread(_scan_recordings, path)
        return {**_usage_from_entries(usage, quota), "deleted_files": 0, "freed_bytes": 0}

    entries = await asyncio.to_thread(_scan_recordings, path)
    total = sum(size for _, size, _ in entries)
    deleted = 0
    freed = 0
    if total > quota:
        target = int(quota * 0.9)
        for _mtime, size, file_path in sorted(entries, key=lambda item: item[0]):
            if total <= target:
                break
            try:
                file_path.unlink()
            except OSError as exc:
                logger.warning("Failed to delete recording %s: %s", file_path, exc)
                continue
            total -= size
            deleted += 1
            freed += size
    if deleted:
        logger.warning(
            "Recording quota enforced: deleted %d file(s), freed %d bytes (quota=%d)",
            deleted,
            freed,
            quota,
        )
    return {
        "files": len(entries) - deleted,
        "bytes": total,
        "quota_bytes": quota,
        "deleted_files": deleted,
        "freed_bytes": freed,
    }


# ---------------------------------------------------------------------------
# 维护入口
# ---------------------------------------------------------------------------


async def run_maintenance_once() -> dict[str, Any]:
    """执行一次清理（调用方负责确保只有一个实例在跑）。"""
    settings = get_settings()
    deleted_jobs = await _delete_jobs_batched(
        days=max(0, settings.retention_job_days),
        max_rows=max(0, settings.retention_job_max_rows),
    )
    deleted_audit = await _delete_audit_batched(
        days=max(0, settings.retention_audit_days),
        max_rows=max(0, settings.retention_audit_max_rows),
    )
    recordings = await enforce_recordings_quota()
    result: dict[str, Any] = {
        "deleted_job_executions": deleted_jobs,
        "deleted_audit_logs": deleted_audit,
        "recordings": recordings,
    }
    if deleted_jobs or deleted_audit:
        logger.info(
            "Retention cleanup finished: jobs=%d, audit_logs=%d",
            deleted_jobs,
            deleted_audit,
        )
    return result


async def run_maintenance_locked() -> dict[str, Any] | None:
    """获取 advisory lock 后执行维护；已有实例在跑时返回 None。"""
    settings = get_settings()
    conn: asyncpg.Connection | None = None
    try:
        conn = await asyncpg.connect(settings.postgres_dsn, timeout=10.0)
        locked = await conn.fetchval("SELECT pg_try_advisory_lock($1)", _MAINTENANCE_LOCK_KEY)
        if not locked:
            logger.debug("Retention maintenance skipped: another instance holds the lock")
            return None
        try:
            return await run_maintenance_once()
        finally:
            with contextlib.suppress(Exception):
                await conn.fetchval("SELECT pg_advisory_unlock($1)", _MAINTENANCE_LOCK_KEY)
    except Exception:  # noqa: BLE001
        logger.exception("Retention maintenance failed")
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()


async def _maintenance_loop() -> None:
    """后台维护循环。单次失败不得终止循环。"""
    while True:
        interval_hours = max(1, get_settings().retention_cleanup_interval_hours)
        await asyncio.sleep(interval_hours * 3600)
        try:
            await run_maintenance_locked()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Retention maintenance loop error")


def start_maintenance_task() -> None:
    """启动后台维护任务（幂等）。web / scheduler 角色均可启动，由 advisory lock 互斥。"""
    global _maintenance_task
    if _maintenance_task is not None and not _maintenance_task.done():
        return
    _maintenance_task = asyncio.create_task(_maintenance_loop())
    logger.info(
        "Retention maintenance started (interval=%sh)",
        get_settings().retention_cleanup_interval_hours,
    )


async def stop_maintenance_task() -> None:
    global _maintenance_task
    task = _maintenance_task
    _maintenance_task = None
    if task is None or task.done():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
