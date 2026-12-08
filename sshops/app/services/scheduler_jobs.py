"""Scheduler Job Execution Entry.

唯一执行入口：APScheduler 的 CronTrigger / 手动触发 都最终走这里。
职责：
- 从 DB 读 scheduled_job 配置
- overlap_policy 判定（skip: 若有同 job 的 running execution 则跳过；queue: 排队等）
- 调用 bulk_executor（和手动 bulk 共享一套逻辑）
- 记录 consecutive_failures / failure_threshold 告警
- 同步 last_run_at 回 DB
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import Any

from ..config import get_settings
from ..exceptions import InvalidArgumentException, PermissionDeniedException
from ..repositories import audit_logs as audit_repo
from ..repositories import bulk_jobs as job_repo
from ..repositories import scheduled_jobs as schedule_repo
from . import bulk_executor

logger = logging.getLogger("sshops.services.scheduler_jobs")

# 同 scheduled_job_id 的 overlap 锁表
_overlap_locks: dict[int, asyncio.Lock] = {}


def _get_overlap_lock(job_id: int) -> asyncio.Lock:
    return _overlap_locks.setdefault(job_id, asyncio.Lock())


async def execute_scheduled_job(
    *,
    scheduled_job_id: int,
    manual: bool = False,
    force: bool = False,
) -> int:
    """APScheduler 回调 / 手动触发 → 统一入口。

    Returns: 创建的 job_execution.id
    """
    row = await schedule_repo.get_scheduled_job(scheduled_job_id)
    if row is None:
        raise InvalidArgumentException(f"定时任务 {scheduled_job_id} 不存在")

    # 1. overlap 策略判定
    lock = _get_overlap_lock(scheduled_job_id)
    owns_lock = False
    try:
        if lock.locked():
            # 已在执行
            policy = row["overlap_policy"]
            if manual and force:
                logger.info("Scheduled job %s force-run (ignore overlap)", row["name"])
            elif policy == "skip" or policy is None:
                logger.info("Scheduled job %s skipped (already running, policy=skip)", row["name"])
                raise _SkipExecException("已有同一任务的执行正在进行中（overlap_policy=skip）")
            elif policy == "queue":
                logger.info("Scheduled job %s queued (already running, policy=queue)", row["name"])
                # 等现有执行完再继续。必须设上限：前一次执行卡死时，
                # 排队触发不能永久占住调度执行槽（对齐 Ansible 的有限等待/超时）。
                queue_timeout = get_settings().scheduler_overlap_queue_timeout_seconds
                try:
                    if queue_timeout > 0:
                        await asyncio.wait_for(lock.acquire(), timeout=float(queue_timeout))
                    else:
                        await lock.acquire()
                    owns_lock = True
                except TimeoutError:
                    logger.warning(
                        "Scheduled job %s queue wait exceeded %ss; skipping this trigger",
                        row["name"],
                        queue_timeout,
                    )
                    raise _SkipExecException(f"等待前一次执行超过 {queue_timeout} 秒（overlap_policy=queue）") from None
            else:
                # 未知策略按失败关闭处理：不并发执行，避免同一任务重复运行
                logger.warning(
                    "Scheduled job %s has unknown overlap_policy=%r, treating as skip",
                    row["name"],
                    policy,
                )
                raise _SkipExecException(f"未知的 overlap_policy：{policy!r}")
        else:
            await lock.acquire()
            owns_lock = True

        return await _run_inner(row, manual=manual)
    except _SkipExecException as exc:
        # 未创建 job_execution 的跳过/前置失败：
        # - 定时触发：返回 0（无执行记录），由 _run_inner 记录失败计数与审计；
        # - 手动触发：转为 400，向用户返回明确原因，而不是 500。
        logger.warning("Scheduled job %s skipped: %s", row["name"], exc.reason)
        if manual:
            raise InvalidArgumentException(exc.reason) from exc
        return 0
    finally:
        if owns_lock:
            with contextlib.suppress(RuntimeError):
                lock.release()


class _SkipExecException(Exception):
    """不创建 job_execution 的内部跳过信号（overlap / RBAC / 目标解析失败）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _persist_failure_state(
    row: Any,
    scheduled_job_id: int,
    new_failures: int,
    *,
    reason: str,
) -> None:
    """写回连续失败计数；达到阈值时熔断停用并审计。

    永久性配置错误（目标资产被删除、命令为空、脚本缺失）如果不在前置阶段计数，
    会每个 cron 周期重复报错且永远不会被停用（Ansible 语义是显式失败而非静默重试）。
    """
    await schedule_repo.update_scheduler_meta(
        scheduled_job_id,
        consecutive_failures=new_failures,
    )
    threshold = int(row["failure_threshold"] or 0)
    if new_failures > 0 and threshold > 0 and new_failures >= threshold:
        logger.warning(
            "Scheduled job %s: consecutive_failures=%d >= threshold=%d — auto-disabling (reason=%s)",
            row["name"],
            new_failures,
            threshold,
            reason,
        )
        await schedule_repo.update_scheduled_job(scheduled_job_id, enabled=False)
        from . import scheduler_service

        await scheduler_service.unregister_job(scheduled_job_id)
        await audit_repo.log_event(
            action="scheduler.auto_disabled",
            object_type="scheduled_job",
            object_id=str(scheduled_job_id),
            result="blocked",
            user_id=int(row["user_id"]),
            detail={
                "name": row["name"],
                "consecutive_failures": new_failures,
                "threshold": threshold,
                "reason": reason,
            },
        )


async def _record_failure(row: Any, scheduled_job_id: int, *, reason: str) -> int:
    """记录一次未进入执行阶段的失败（目标解析/配置错误），返回新的连续失败次数。"""
    new_failures = int(row["consecutive_failures"] or 0) + 1
    logger.warning(
        "Scheduled job %s failed before execution (reason=%s, consecutive_failures=%d)",
        row["name"],
        reason,
        new_failures,
    )
    await _persist_failure_state(row, scheduled_job_id, new_failures, reason=reason)
    return new_failures


async def _run_inner(row: Any, *, manual: bool) -> int:
    """实际执行逻辑（lock 已持有）。"""
    scheduled_job_id = int(row["id"])
    job_type = row["job_type"]
    created_at = datetime.now(tz=UTC)

    # 1. 解析目标（以任务创建者身份校验资产组 scope；权限被收回则跳过并审计）
    target_selector = dict(row["target_selector"] or {})
    try:
        targets = await bulk_executor.resolve_target_assets(
            asset_ids=target_selector.get("asset_ids"),
            group_ids=target_selector.get("group_ids"),
            tags=target_selector.get("tags"),
            ci_type=target_selector.get("ci_type"),
            user_id=int(row["user_id"]),
            operation_types=(str(job_type),),
        )
    except PermissionDeniedException as exc:
        await audit_repo.log_event(
            action="scheduler.rbac_blocked",
            object_type="scheduled_job",
            object_id=str(scheduled_job_id),
            result="blocked",
            user_id=int(row["user_id"]),
            detail={"name": row["name"], "reason": exc.message},
        )
        logger.warning("Scheduled job %s blocked by RBAC: %s", row["name"], exc.message)
        raise _SkipExecException(f"权限校验未通过：{exc.message}") from exc
    except InvalidArgumentException as exc:
        # 目标选择器无匹配 / 超过单作业上限属于永久性配置错误：
        # 必须计入 consecutive_failures，达到阈值后自动停用，避免每周期静默刷错。
        await _record_failure(row, scheduled_job_id, reason=f"target_resolution_failed: {exc.message}")
        raise _SkipExecException(f"目标解析失败：{exc.message}") from exc

    # 2. 取 command / script content
    if job_type == "bulk_command":
        command = row["command"] or ""
        if not command:
            await _record_failure(row, scheduled_job_id, reason="empty_command")
            raise _SkipExecException(f"定时任务 {row['name']} 的命令为空")
    elif job_type == "bulk_script":
        from ..repositories import scripts as script_repo

        script = await script_repo.get_script_version(int(row["script_id"]))
        if script is None:
            await _record_failure(row, scheduled_job_id, reason="script_missing")
            raise _SkipExecException(f"定时任务 {row['name']} 引用的脚本不存在")
        command = script["content"]
    else:
        await _record_failure(row, scheduled_job_id, reason=f"unknown_job_type: {job_type}")
        raise _SkipExecException(f"未知的定时任务类型：{job_type}")

    # 3. 创建 job_execution + 目标行 + 调度元数据
    # 任何一步失败都必须落终态并计入熔断，否则作业会永远 pending、每个周期重复报错。
    job_exec_id: int | None = None
    try:
        # 原子创建 job + 目标行：避免中间崩溃留下 total_targets=0 的 pending 孤儿
        job_exec = await job_repo.create_job_execution_with_targets(
            target_rows=targets,
            user_id=int(row["user_id"]),
            job_type=job_type,
            command=command,
            script_id=int(row["script_id"]) if row["script_id"] else None,
            script_version=int(script["version"]) if job_type == "bulk_script" else None,
            parameters=dict(row["parameters"] or {}),
            targets_selected=targets,
            execution_strategy="parallel",
            max_concurrency=20,
            scheduled_job_id=scheduled_job_id,
            executor_role=get_settings().app_role.value,
        )
        job_exec_id = int(job_exec["id"])

        # 5. 更新 scheduled_jobs.last_run_at / next_run_at
        # 仅为可观测元数据，写失败不应阻断已创建的执行
        with contextlib.suppress(Exception):
            await schedule_repo.update_scheduler_meta(
                scheduled_job_id,
                last_run_at=created_at,
                next_run_at=None,  # scheduler_service.reload 会回填
            )
    except Exception:
        logger.exception("Scheduled job %s: failed to create execution record", row["name"])
        if job_exec_id is not None:
            with contextlib.suppress(Exception):
                await job_repo.mark_unfinished_targets(job_exec_id, status="skipped", error_reason="job_setup_failed")
            with contextlib.suppress(Exception):
                await job_repo.update_job_execution(job_exec_id, status="failed", finished_at=datetime.now(tz=UTC))
        await _record_failure(row, scheduled_job_id, reason="job_setup_failed")
        raise _SkipExecException(f"定时任务 {row['name']} 的执行记录创建失败") from None

    assert job_exec_id is not None  # 上面的 except 分支必然 raise

    # 6. 执行（调用 bulk_executor 主逻辑）
    try:
        results = await bulk_executor.execute_bulk_job(
            job_id=job_exec_id,
            user_id=int(row["user_id"]),
            command=command,
            targets=targets,
            strategy="parallel",
            max_concurrency=20,
            error_strategy="continue_on_error",
            operation_type=str(job_type),
            # 使用任务上已配置的重试参数（对齐 Ansible retries/delay），此前这些字段仅入库未生效
            retry_count=int(row["retry_count"] or 0),
            retry_backoff_base=float(row["retry_backoff_base"] or 1.0),
            retry_jitter=float(row["retry_jitter"] or 0.0),
        )

        # 7. 更新 consecutive_failures
        # 主动取消/进程中断不是任务自身失败：不计入也不清零，避免"取消一次就重置熔断"。
        job_status = await job_repo.get_job_status(job_exec_id)
        if job_status in ("cancelled", "interrupted"):
            logger.info(
                "Scheduled job %s execution %s ended as %s, skip failure accounting",
                row["name"],
                job_exec_id,
                job_status,
            )
            return job_exec_id

        # 任意目标未成功即视为本轮失败（此前 <50% 失败率会清零，导致长期部分失败
        # 的定时任务永远不会触发 failure_threshold 熔断）。阈值为 0 时不启用熔断。
        unsuccessful = sum(1 for r in results if r["status"] != "success")
        if not results:
            unsuccessful = 1
        new_failures = int(row["consecutive_failures"] or 0) + 1 if unsuccessful > 0 else 0

        await _persist_failure_state(
            row,
            scheduled_job_id,
            new_failures,
            reason="execution_failure_rate",
        )
    except Exception:
        logger.exception("Scheduled job %s execution failed", row["name"])
        new_failures = int(row["consecutive_failures"] or 0) + 1
        await _persist_failure_state(
            row,
            scheduled_job_id,
            new_failures,
            reason="execution_exception",
        )

    return job_exec_id
