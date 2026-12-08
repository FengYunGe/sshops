"""Bulk Execution API 路由。

设计：
- POST /api/bulk/preview — 目标选择器预解析（不执行，只返回最终资产列表让用户确认）
- POST /api/bulk/commands — 创建 job → 写 targets → 返回 job_id → 异步执行
- GET /api/bulk/jobs — 列表
- GET /api/bulk/jobs/{id} — 详情 + 汇总
- GET /api/bulk/jobs/{id}/targets — 逐目标结果
- POST /api/bulk/jobs/{id}/cancel — 取消（内存 stop_event + 标记 cancelled）
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, Request

from ...config import get_settings
from ...exceptions import RateLimitedException
from ...schemas.bulk import (
    BulkCommandRequest,
    BulkJobResponse,
    BulkScriptRequest,
)
from ...services import bulk_executor
from ...services.auth import assert_any_permission, assert_permission, can_view_all
from ...services.redaction import mask_command_secrets
from .. import deps

logger = logging.getLogger("sshops.api.bulk")

router = APIRouter(prefix="/api/bulk", tags=["bulk"])


@router.post("/preview")
async def preview_targets(
    body: dict[str, Any],
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    """解析目标选择器 → 返回最终资产列表。不写数据库、不执行。"""
    await assert_any_permission(current_user["user_id"], "bulk_command", "bulk_script")

    # 空选择器会解析为"全部可见资产"，预览同样必须显式指定条件（与执行接口一致）
    if not any(body.get(k) for k in ("asset_ids", "group_ids", "tags", "ci_type")):
        from ...exceptions import InvalidArgumentException

        raise InvalidArgumentException("必须至少指定一种目标选择条件（asset_ids/group_ids/tags/ci_type）")

    targets = await bulk_executor.resolve_target_assets(
        asset_ids=body.get("asset_ids"),
        group_ids=body.get("group_ids"),
        tags=body.get("tags"),
        ci_type=body.get("ci_type"),
        user_id=current_user["user_id"],
        operation_types=("bulk_command", "bulk_script"),
    )
    return {
        "total": len(targets),
        "targets": [
            {
                "asset_id": t["asset_id"],
                "asset_name": t.get("asset_name"),
                "host": t.get("host"),
                "port": t.get("port"),
                "protocol_pref": t.get("protocol_pref"),
                "credential_id": t.get("credential_id"),
            }
            for t in targets
        ],
    }


async def _run_job_async(job_id: int, *, slot_acquired: bool = False) -> None:
    """后台执行（asyncio.create_task 用）。任务由 bulk_executor.register_background_task 持强引用。"""
    executor_started = False
    try:
        from ...repositories import bulk_jobs as job_repo

        job = await job_repo.get_job_execution(job_id)
        if job is None:
            return

        targets = list(job["targets_selected"] or [])
        executor_started = True
        await bulk_executor.execute_bulk_job(
            job_id=job_id,
            user_id=int(job["user_id"]),
            command=job.get("command") or "",
            targets=targets,
            strategy=job["execution_strategy"],
            max_concurrency=int(job["max_concurrency"]),
            batch_size=job.get("batch_size"),
            batch_delay_seconds=job.get("batch_delay_seconds"),
            error_strategy=job["error_strategy"],
            batch_failure_threshold=job.get("batch_failure_threshold"),
            operation_type=str(job["job_type"]),
            slot_acquired=slot_acquired,
        )
    except asyncio.CancelledError:
        # 优雅停机：作业终止信号已由 executor 处理，这里不重复写状态
        raise
    except Exception:
        logger.exception("Bulk job %d failed", job_id)
        # 兜底终态：对齐 Ansible "任务必定产生结果"，避免作业永远停在 pending/running。
        from ...repositories import bulk_jobs as job_repo

        with contextlib.suppress(Exception):
            job = await job_repo.get_job_execution(job_id)
            if job is not None and job["status"] in ("pending", "running"):
                await job_repo.mark_unfinished_targets(job_id, status="skipped", error_reason="executor_crashed")
                await job_repo.update_job_execution(job_id, status="failed", finished_at=datetime.now(tz=UTC))
    finally:
        # executor 未真正启动（作业行不存在/读取失败）时，提交阶段占用的槽位必须归还
        if slot_acquired and not executor_started:
            bulk_executor.release_job_slot()


def _spawn_job_task(job_id: int, *, slot_acquired: bool = False) -> None:
    """创建后台执行任务并登记强引用（无引用的 task 可能被 GC 中途丢弃）。"""
    try:
        task = asyncio.create_task(_run_job_async(job_id, slot_acquired=slot_acquired))
    except BaseException:
        if slot_acquired:
            bulk_executor.release_job_slot()
        raise
    bulk_executor.register_background_task(task)


def _acquire_slot_or_raise() -> None:
    """准入：占用一个运行中作业槽位，已达上限立即 429。"""
    if not bulk_executor.try_acquire_job_slot():
        raise RateLimitedException("批量作业并发数已达上限（BULK_MAX_RUNNING_JOBS），请等待运行中的作业结束")


async def _create_job_atomic(
    *, targets: list[dict[str, Any]], idempotency_key: str | None, **job_fields: Any
) -> tuple[Any, bool]:
    """原子创建作业与目标行，返回 (作业行, 是否为新建)。

    分两次事务写入时，进程在中间崩溃会留下 total_targets=0 的 pending 孤儿作业；
    统一在一个事务内完成，失败则完全不落库。
    携带幂等键且命中既有作业时返回 created=False，调用方不应重复执行。
    """
    from ...repositories import bulk_jobs as job_repo

    return await job_repo.create_job_execution_with_targets_idempotent(
        target_rows=targets,
        idempotency_key=idempotency_key,
        **job_fields,
    )


def _normalize_idempotency_key(raw: str | None) -> str | None:
    """规范化 Idempotency-Key。空白视为未提供，超长直接拒绝。"""
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        return None
    if len(key) > 255:
        from ...exceptions import InvalidArgumentException

        raise InvalidArgumentException("Idempotency-Key 长度不能超过 255 个字符")
    return key


def _masked_job(row: Any) -> dict[str, Any]:
    """作业响统一转 dict 并脱敏命令正文。

    创建脚本作业时 command 是脚本原文，若不脱敏会绕过“版本正文仅
    script_manage 可读”的限制。
    """
    payload = dict(row)
    payload["command"] = mask_command_secrets(payload.get("command"))
    return payload


@router.post("/commands", response_model=BulkJobResponse)
async def create_bulk_command_job(
    request: Request,
    body: BulkCommandRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "bulk_command")
    idem = _normalize_idempotency_key(idempotency_key)

    # 1. 解析目标（含资产组 scope 校验，含无权目标时整体拒绝）
    targets = await bulk_executor.resolve_target_assets(
        asset_ids=body.targets.asset_ids,
        group_ids=body.targets.group_ids,
        tags=body.targets.tags,
        ci_type=body.targets.ci_type,
        user_id=current_user["user_id"],
        operation_types=("bulk_command",),
    )

    # 2. 原子创建 job + 目标行（避免留下 total_targets=0 的 pending 孤儿作业）
    #    同一用户同一 Idempotency-Key 重复提交返回既有作业，不重复执行
    #    先占准入槽位：超限立即 429，不创建作业行；幂等命中/创建失败时归还槽位
    _acquire_slot_or_raise()
    try:
        job, created = await _create_job_atomic(
            targets=targets,
            idempotency_key=idem,
            user_id=current_user["user_id"],
            job_type="bulk_command",
            command=body.command,
            targets_selected=targets,
            execution_strategy=body.strategy.value,
            max_concurrency=body.max_concurrency,
            batch_size=body.batch_size,
            batch_delay_seconds=body.batch_delay_seconds,
            error_strategy=body.error_strategy.value,
            batch_failure_threshold=body.batch_failure_threshold,
            executor_role=get_settings().app_role.value,
        )
    except BaseException:
        bulk_executor.release_job_slot()
        raise

    # 3. 后台执行（uvicorn 已有事件循环；强引用登记，停机时统一收尾）
    if created:
        _spawn_job_task(int(job["id"]), slot_acquired=True)
    else:
        # 幂等重复提交没有创建新作业，归还占位
        bulk_executor.release_job_slot()

    return _masked_job(job)


# --- 脚本批量执行（占位，脚本版本解析已在 scripts.py 里实现） ---


@router.post("/scripts", response_model=BulkJobResponse)
async def create_bulk_script_job(
    request: Request,
    body: BulkScriptRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "bulk_script")
    idem = _normalize_idempotency_key(idempotency_key)

    # 解析目标（按脚本执行权限做资产组 scope 校验）
    targets = await bulk_executor.resolve_target_assets(
        asset_ids=body.targets.asset_ids,
        group_ids=body.targets.group_ids,
        tags=body.targets.tags,
        ci_type=body.targets.ci_type,
        user_id=current_user["user_id"],
        operation_types=("bulk_script",),
    )

    # 取脚本内容（用于 command 字段）
    from ...repositories import scripts as script_repo

    version = await script_repo.get_script_version(body.script_id, body.script_version)
    if version is None:
        from ...exceptions import NotFoundException

        raise NotFoundException("script_version", f"{body.script_id}:{body.script_version or 'latest'}")

    command = version["content"]
    version_num = int(version["version"])

    _acquire_slot_or_raise()
    try:
        job, created = await _create_job_atomic(
            targets=targets,
            idempotency_key=idem,
            user_id=current_user["user_id"],
            job_type="bulk_script",
            command=command,
            script_id=body.script_id,
            script_version=version_num,
            parameters=body.parameters,
            targets_selected=targets,
            execution_strategy=body.strategy.value,
            max_concurrency=body.max_concurrency,
            batch_size=body.batch_size,
            batch_delay_seconds=body.batch_delay_seconds,
            error_strategy=body.error_strategy.value,
            batch_failure_threshold=body.batch_failure_threshold,
            executor_role=get_settings().app_role.value,
        )
    except BaseException:
        bulk_executor.release_job_slot()
        raise

    if created:
        _spawn_job_task(int(job["id"]), slot_acquired=True)
    else:
        bulk_executor.release_job_slot()
    return _masked_job(job)


# --- 查询 ---


@router.get("/jobs")
async def list_jobs(
    status: str | None = None,
    user_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...config import MAX_LIST_LIMIT
    from ...repositories import bulk_jobs as job_repo

    await assert_any_permission(current_user["user_id"], "job_view", "bulk_command", "audit_view")

    # 普通用户只能看到自己的作业；管理员与审计角色可看全量
    effective_user = user_id if await can_view_all(current_user["user_id"]) else current_user["user_id"]

    # DEF-04：分页硬上限，防止一次性拉取超大列表
    limit = min(limit, MAX_LIST_LIMIT)

    rows = await job_repo.list_job_executions(
        status=status,
        user_id=effective_user,
        limit=limit,
        offset=offset,
    )
    out = []
    for row in rows:
        out.append(_masked_job(row))
    return out


@router.get("/jobs/{job_id}", response_model=BulkJobResponse)
async def get_job(
    job_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...exceptions import NotFoundException
    from ...repositories import bulk_jobs as job_repo

    await assert_any_permission(current_user["user_id"], "job_view", "bulk_command", "audit_view")
    row = await job_repo.get_job_execution(job_id)
    if row is None or (
        not await can_view_all(current_user["user_id"]) and int(row["user_id"]) != int(current_user["user_id"])
    ):
        raise NotFoundException("bulk_job", job_id)

    return _masked_job(row)


@router.get("/jobs/{job_id}/targets")
async def list_job_targets(
    job_id: int,
    status: str | None = None,
    limit: int = 200,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...config import MAX_LIST_LIMIT
    from ...exceptions import NotFoundException
    from ...repositories import bulk_jobs as job_repo

    await assert_any_permission(current_user["user_id"], "job_view", "bulk_command", "audit_view")
    job = await job_repo.get_job_execution(job_id)
    if job is None or (
        not await can_view_all(current_user["user_id"]) and int(job["user_id"]) != int(current_user["user_id"])
    ):
        raise NotFoundException("bulk_job", job_id)

    # DEF-04：分页硬上限
    limit = min(limit, MAX_LIST_LIMIT)

    rows = await job_repo.list_job_execution_targets(
        job_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return [dict(row) for row in rows]


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(
    request: Request,
    job_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    """取消作业。

    语义：
    - 运行中（本进程）：置位 stop_event，未开始的目标在下一个协作点标记 skipped，
      正在执行的命令受 SSH exec 超时约束，作业最终写入 cancelled；
    - pending / 已结束：直接把 DB 状态改为 cancelled（幂等）。
    """
    await assert_any_permission(current_user["user_id"], "bulk_command", "bulk_script")
    from ...exceptions import NotFoundException
    from ...repositories import bulk_jobs as job_repo

    job = await job_repo.get_job_execution(job_id)
    if job is None or (
        not await can_view_all(current_user["user_id"]) and int(job["user_id"]) != int(current_user["user_id"])
    ):
        raise NotFoundException("bulk_job", job_id)

    if job["status"] in ("pending", "running"):
        # 先写 DB（覆盖执行器尚未注册取消信号的竞态：executor 启动时会复查该状态），
        # 再向进程内执行器下发停止信号
        row = await job_repo.update_job_execution(job_id, status="cancelled")
        bulk_executor.request_cancel(job_id)
        return dict(row) if row is not None else None

    # 已有终态的作业不允许被取消接口改写历史状态（幂等返回现状）
    return dict(job)
