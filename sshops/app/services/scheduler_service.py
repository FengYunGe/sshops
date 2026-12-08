"""Scheduler Service —— APScheduler AsyncIOScheduler 封装。

设计原则（来自经验）：
1. **唯一启动入口**：整个进程只 start 一次 scheduler，幂等保护
2. **幂等注册**：每条 scheduled_job 用 `job_{db_id}` 作为 APScheduler job id，
   add_job 前先 remove_job（如果已存在）。CRUD 时同步调用 reconfigure.
3. **timezone 显式配置**：从 DB 读 timezone（默认 UTC），显式传给 CronTrigger。
   时区解析失败 → 记录 WARNING 并 fallback UTC。
4. **配置来源唯一**：每次 reload_enabled_jobs 从 DB 读 enabled=true 的行，
   而不是从内存状态猜测。避免多实例重复注册。
5. **misfire 处理**：grace_time 默认 60s（misfire 超过 1min 跳过），
   coalesce=True（连续错过只补一次）。
6. **overlap 统一走入口层**：调度回调函数内部实现 skip/queue 策略，
   而不是依赖 APScheduler 的默认 max_instances（它只管同一实例内）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from ..config import get_settings
from ..db.pool import get_pool
from ..repositories import scheduled_jobs as repo
from .scheduler_jobs import execute_scheduled_job

_scheduler: AsyncIOScheduler | None = None
_start_lock = asyncio.Lock()  # 防止并发 start

# scheduler 选主：PostgreSQL advisory lock 的专用连接。
# 持有期间其他进程的 scheduler 启动会被拒绝，防止双实例重复执行 cron（对齐 Ansible 控制节点单点语义）。
# 连接关闭时锁自动释放（进程崩溃也安全）。
_advisory_lock_key = 0x5353484F  # "SSHO" 的整数表示，固定常量
_advisory_conn: Any = None
_watchdog_task: asyncio.Task[Any] | None = None


async def _acquire_advisory_lock() -> None:
    """获取 scheduler 主锁。旧连接失效时先关闭再重连。

    带有限重试：滚动发布/进程刚退出时，旧连接可能尚未被 PostgreSQL 判定失效，
    短暂等待可避免"上一次实例刚挂、新实例起不来"的雪崩。重试耗尽仍被占用则失败关闭。
    """
    global _advisory_conn
    import asyncpg

    from ..config import get_settings

    if _advisory_conn is not None:
        try:
            await _advisory_conn.close()
        except Exception:  # noqa: BLE001
            logger.debug("old advisory connection close failed", exc_info=True)
        _advisory_conn = None

    last_error: Exception | None = None
    for attempt in range(1, 6):
        conn = None
        try:
            conn = await asyncpg.connect(get_settings().postgres_dsn, timeout=10.0)
            locked = await conn.fetchval("SELECT pg_try_advisory_lock($1)", _advisory_lock_key)
            if locked:
                _advisory_conn = conn
                return
            await conn.close()
            last_error = RuntimeError(
                "另一个 SSHops scheduler 实例已持有调度主锁（pg_advisory_lock）。"
                "本实例拒绝启动，请确保 scheduler 只部署一个副本。"
            )
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if conn is not None:
                with contextlib.suppress(Exception):
                    await conn.close()
        if attempt < 5:
            logger.warning(
                "Scheduler advisory lock attempt %d/5 failed (%s), retrying in 2s",
                attempt,
                last_error,
            )
            await asyncio.sleep(2.0)
    raise RuntimeError(f"无法获取 scheduler 主锁：{last_error}")


async def _scheduler_watchdog() -> None:
    """主锁存活监控。

    PostgreSQL advisory lock 是会话级的：专用连接断开（网络抖动/DB 重启）后锁会自动释放，
    但 scheduler 仍在跑 → 另一个实例可能拿到锁并重复执行 cron。看门狗必须发现并处理：
    - 能重新拿锁：继续运行；
    - 拿不到锁（已有新主）：立即停掉本地 scheduler，让健康检查转为 503，由编排层重启/路由。
    """
    while True:
        await asyncio.sleep(15)
        if _scheduler is None or not _scheduler.running:
            return
        alive = False
        if _advisory_conn is not None and not _advisory_conn.is_closed():
            try:
                await _advisory_conn.fetchval("SELECT 1")
                alive = True
            except Exception:  # noqa: BLE001
                logger.error("Scheduler advisory connection lost", exc_info=True)
        if alive:
            continue
        logger.error("Scheduler leadership lost, attempting to re-acquire advisory lock")
        try:
            await _acquire_advisory_lock()
            logger.warning("Scheduler advisory lock re-acquired")
        except Exception:  # noqa: BLE001
            global _watchdog_task
            logger.critical("Cannot re-acquire scheduler leadership; stopping local scheduler to avoid split-brain")
            # 先解除自引用，避免 shutdown_scheduler 尝试 cancel/await 当前任务自身
            _watchdog_task = None
            await shutdown_scheduler()
            return


logger = logging.getLogger("sshops.services.scheduler_service")


# ===================================================================
# 进程内全局单例
# ===================================================================


def get_scheduler() -> AsyncIOScheduler | None:
    return _scheduler


def _resolve_timezone(tz_name: str) -> Any:
    """安全解析 timezone，失败 fallback UTC。"""
    if not tz_name:
        return UTC
    try:
        return ZoneInfo(tz_name)
    except Exception:
        logger.warning("Invalid timezone '%s', falling back to UTC", tz_name)
        return UTC


def _parse_cron_fields(expr: str) -> tuple[str, ...]:
    """把 APScheduler cron expr 解析为字段 tuple。

    APScheduler 3.x CronTrigger 支持 5 段或 6 段（秒可省略）。
    """
    parts = expr.strip().split()
    if len(parts) == 5:
        return ("0",) + tuple(parts)  # 无前缀秒字段
    if len(parts) == 6:
        return tuple(parts)
    # 兜底：5 段
    logger.warning("Unexpected cron fields count %d: %s, assuming 5", len(parts), expr)
    return ("0",) + tuple(parts[:5])


def _build_trigger(row: Any) -> CronTrigger:
    """从 DB row 构建 CronTrigger，时区显式配置。"""
    tz = _resolve_timezone(row["timezone"])
    sec, minute, hour, day, month, day_of_week = _parse_cron_fields(row["cron_expression"])
    return CronTrigger(
        second=sec,
        minute=minute,
        hour=hour,
        day=day,
        month=month,
        day_of_week=day_of_week,
        timezone=tz,
    )


# ===================================================================
# 启动 / 关闭
# ===================================================================


async def start_scheduler() -> None:
    """唯一启动入口（幂等）。

    1. 检查 DB 池已初始化（get_pool() 抛异常 → 记日志返回）
    2. 获取 PostgreSQL advisory lock（选主；已有 scheduler 实例时启动失败）
    3. 实例化 AsyncIOScheduler
    4. 从 DB 加载 enabled jobs → 幂等注册
    5. scheduler.start()
    """
    global _scheduler, _advisory_conn

    async with _start_lock:
        if _scheduler is not None and _scheduler.running:
            logger.warning("Scheduler already running, skip")
            return

        # DB 池检查
        try:
            pool = get_pool()
            await pool.fetch("SELECT 1")  # 验证 DB 可达
        except Exception as exc:
            logger.error("Scheduler startup aborted: DB not ready (%s)", exc)
            raise

        # --- advisory lock 选主：双 scheduler 实例会在此处失败而不是静默重复执行 ---
        await _acquire_advisory_lock()
        logger.info("Scheduler advisory lock acquired (key=%s)", _advisory_lock_key)

        # 调度器并发语义显式配置化：默认 max_instances=1 / coalesce=True / misfire_grace=60s。
        # 这些值直接决定"停机恢复后是否补跑多次""同一任务是否重叠"，必须可审计、可调整。
        sched_settings = get_settings()
        _scheduler = AsyncIOScheduler(
            timezone=UTC,
            job_defaults={
                "misfire_grace_time": sched_settings.scheduler_misfire_grace_seconds,
                "coalesce": sched_settings.scheduler_coalesce,
                "max_instances": sched_settings.scheduler_max_instances,
            },
        )
        _scheduler.start()
        logger.info(
            "AsyncIOScheduler started (timezone=UTC, max_instances=%d, coalesce=%s, misfire_grace=%ss)",
            sched_settings.scheduler_max_instances,
            sched_settings.scheduler_coalesce,
            sched_settings.scheduler_misfire_grace_seconds,
        )

        # 从 DB 加载 enabled jobs
        await reload_enabled_jobs()

        # 主锁存活监控（防止数据库连接断开后无锁运行导致双实例重复执行）
        global _watchdog_task
        _watchdog_task = asyncio.create_task(_scheduler_watchdog())


async def shutdown_scheduler() -> None:
    global _scheduler, _advisory_conn, _watchdog_task
    if _watchdog_task is not None and not _watchdog_task.done():
        _watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await _watchdog_task
    _watchdog_task = None
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("AsyncIOScheduler shutdown")
    _scheduler = None
    # 关闭专用连接 → advisory lock 自动释放
    if _advisory_conn is not None:
        try:
            await _advisory_conn.close()
        except Exception:  # noqa: BLE001
            logger.debug("advisory lock connection close failed", exc_info=True)
        _advisory_conn = None


# ===================================================================
# 注册 / 重载
# ===================================================================


async def reload_enabled_jobs() -> int:
    """从 DB 全量重载 enabled scheduled_jobs。

    流程：
    1. 列出当前 scheduler 里已有的 job ids
    2. 从 DB 读 enabled 行
    3. DB 行 → 幂等 add_job（先 remove 再 add）
    4. DB 没有但 scheduler 有的 → remove（DB 端 disabled/soft-deleted）

    Returns: 本次加载的 job 数量
    """
    if _scheduler is None or not _scheduler.running:
        raise RuntimeError("Scheduler not running")

    db_rows = await repo.get_enabled_scheduled_jobs()
    db_job_ids = {int(row["id"]) for row in db_rows}
    existing_ids = {job.id for job in _scheduler.get_jobs()}

    # DB 有但 scheduler 没有 → add；两边都有 → reconfigure；scheduler 有但 DB 没有 → remove
    for row in db_rows:
        try:
            await _register_or_reconfigure(row)
        except Exception as exc:
            logger.error("Failed to register scheduled_job %s (%s): %s", row["id"], row["name"], exc)

    for sid in existing_ids - {f"job_{j}" for j in db_job_ids}:
        try:
            _scheduler.remove_job(sid)
            logger.info("Removed APScheduler job %s (no longer in DB)", sid)
        except Exception as exc:
            logger.debug("remove_job %s failed: %s", sid, exc)

    # 同步 next_run_at 回 DB
    await _sync_next_run_at_to_db()

    return len(db_rows)


async def register_job(job_row: Any) -> None:
    """单个 scheduled_job 注册/更新到 scheduler（DB 端已更新后调用）。"""
    if _scheduler is None or not _scheduler.running:
        logger.warning("Scheduler not running, cannot register job %s", job_row["id"])
        return
    if not bool(job_row["enabled"]):
        await unregister_job(int(job_row["id"]))
        return
    await _register_or_reconfigure(job_row)
    await _sync_next_run_at_to_db()


async def unregister_job(job_id: int) -> None:
    """从 scheduler 移除单个 job（DB disabled / soft-deleted 时调用）。"""
    if _scheduler is None or not _scheduler.running:
        return
    sid = f"job_{job_id}"
    try:
        _scheduler.remove_job(sid)
        logger.info("Removed APScheduler job %s", sid)
    except Exception as exc:
        logger.debug("remove_job %s failed (may not exist): %s", sid, exc)


async def _register_or_reconfigure(row: Any) -> None:
    assert _scheduler is not None
    job_id = int(row["id"])
    sid = f"job_{job_id}"

    # 先 remove（幂等）
    with contextlib.suppress(Exception):
        _scheduler.remove_job(sid)

    trigger = _build_trigger(row)
    _scheduler.add_job(
        func=execute_scheduled_job,
        trigger=trigger,
        id=sid,
        name=row["name"],
        kwargs={
            "scheduled_job_id": job_id,
        },
        replace_existing=True,
        misfire_grace_time=60,
        coalesce=True,
        max_instances=1,
    )
    logger.info("Registered scheduler job %s: %s (%s)", sid, row["name"], row["cron_expression"])


async def _sync_next_run_at_to_db() -> None:
    """把 APScheduler 计算的 next_run_at 同步回 DB 行。"""
    if _scheduler is None:
        return
    for job in _scheduler.get_jobs():
        if job.next_run_time is None:
            continue
        try:
            db_id = int(job.id.replace("job_", ""))
            next_at = job.next_run_time
            if next_at.tzinfo is None:
                next_at = next_at.replace(tzinfo=UTC)
            await repo.update_scheduler_meta(db_id, next_run_at=next_at)
        except Exception as exc:
            logger.debug("sync next_run_at for %s failed: %s", job.id, exc)


# ===================================================================
# 立即触发（手动）
# ===================================================================


async def trigger_job_now(scheduled_job_id: int, *, force: bool = False) -> int:
    """手动立即执行，不受 cron 限制。

    返回：创建的 job_execution.id
    """
    row = await repo.get_scheduled_job(scheduled_job_id)
    if row is None:
        from ..exceptions import NotFoundException

        raise NotFoundException("scheduled_job", scheduled_job_id)

    return await execute_scheduled_job(
        scheduled_job_id=scheduled_job_id,
        manual=True,
        force=force,
    )
