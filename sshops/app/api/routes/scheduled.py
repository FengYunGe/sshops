"""Scheduled Jobs API 路由 —— CRUD + 立即触发 + cron 预览 + scheduler 同步。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, Depends, Request

from ...schemas.scheduled import (
    CronPreviewResponse,
    ImmediateTriggerRequest,
    ScheduledJobCreate,
    ScheduledJobResponse,
    ScheduledJobUpdate,
)
from ...services.auth import assert_any_permission, assert_permission, can_view_all
from ...services.redaction import mask_command_secrets
from .. import deps

logger = __import__("logging").getLogger("sshops.api.scheduled")

router = APIRouter(prefix="/api/scheduled-jobs", tags=["scheduled"])


# ---------------------------------------------------------------------------
# Cron 预览（需要登录 + schedule_manage 权限，不访问 DB）
# ---------------------------------------------------------------------------


@router.post("/cron-preview", response_model=CronPreviewResponse)
async def cron_preview(
    body: dict[str, str],
    _perm: None = Depends(deps.require_schedule_manage()),
) -> CronPreviewResponse:
    """即时预览 cron 表达式在指定时区下未来 5 次触发时间。"""
    # 兼容创建接口使用的 cron_expression 字段名
    expr = (body.get("cron") or body.get("cron_expression") or "").strip()
    # DEF-03：用显式 None 判断而非 or，否则空字符串会被静默替换成 UTC
    tz_name = body.get("timezone")
    if tz_name is None:
        tz_name = "UTC"
    else:
        tz_name = str(tz_name).strip()
        if not tz_name:
            return CronPreviewResponse(valid=False, error="时区不能为空字符串")

    parts = expr.split()
    if len(parts) not in (5, 6):
        return CronPreviewResponse(valid=False, error=f"Cron 表达式应为 5 或 6 段，当前为 {len(parts)} 段")

    # 严格字符校验：拒绝 ; $ ` ( ) | 等 shell 元字符，避免命名 weekday 后缀被误判为合法
    from ...schemas.scheduled import validate_cron_expression

    try:
        validate_cron_expression(expr)
    except ValueError as exc:
        return CronPreviewResponse(valid=False, error=str(exc))

    try:
        if len(parts) == 6:
            sec, minute, hour, day, month, dow = parts
        else:
            sec, minute, hour, day, month, dow = "0", *parts

        try:
            tz = ZoneInfo(tz_name)
        except Exception as exc:
            # DEF-03：无效时区返回 valid=False，而不是静默回退 UTC
            return CronPreviewResponse(
                valid=False,
                error=f"无效时区：{tz_name!r}（{exc.__class__.__name__}）",
            )

        trigger = CronTrigger(
            second=sec,
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=dow,
            timezone=tz,
        )
    except Exception as exc:
        return CronPreviewResponse(valid=False, error=f"Cron 表达式无效：{exc}")

    # 未来 5 次
    now = datetime.now(tz=tz)
    run_times = []
    for _ in range(5):
        next_t = trigger.get_next_fire_time(None, now)
        if next_t is None:
            break
        run_times.append(next_t.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z"))
        now = next_t + timedelta(seconds=1)

    return CronPreviewResponse(valid=True, next_5_runs=run_times)


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


@router.get("")
async def list_jobs(
    enabled_only: bool = False,
    limit: int = 100,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...config import MAX_LIST_LIMIT
    from ...repositories import scheduled_jobs as repo

    await assert_any_permission(current_user["user_id"], "schedule_view", "schedule_manage")

    # DEF-04：分页硬上限
    limit = min(limit, MAX_LIST_LIMIT)

    # 非管理员/审计角色只能看到自己创建的定时任务，避免暴露他人的命令与时刻表
    view_all = await can_view_all(current_user["user_id"])
    rows = await repo.list_scheduled_jobs(
        enabled_only=enabled_only,
        limit=limit,
        offset=offset,
        user_id=None if view_all else current_user["user_id"],
    )
    out = []
    for row in rows:
        item = dict(row)
        item["command"] = mask_command_secrets(item.get("command"))
        out.append(item)
    return out


@router.post("", response_model=ScheduledJobResponse)
async def create_job(
    request: Request,
    body: ScheduledJobCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "schedule_manage")

    from ...repositories import scheduled_jobs as repo

    row = await repo.create_scheduled_job(
        user_id=current_user["user_id"],
        name=body.name,
        job_type=body.job_type.value,
        command=body.command,
        script_id=body.script_id,
        parameters=body.parameters,
        target_selector=body.target_selector,
        cron_expression=body.cron_expression,
        timezone=body.timezone,
        overlap_policy=body.overlap_policy.value,
        retry_count=body.retry_count,
        retry_backoff_base=body.retry_backoff_base,
        retry_jitter=body.retry_jitter,
        webhook_url=body.webhook_url,
        failure_threshold=body.failure_threshold,
        enabled=body.enabled,
    )

    # 同步到 scheduler（如果 enabled）
    if body.enabled:
        try:
            from ...services import scheduler_service as svc

            await svc.register_job(row)
        except Exception as exc:
            logger.warning("Cannot register new scheduled job (scheduler may not be running): %s", exc)

    await _audit(request, "scheduled_job.create", row["id"], current_user["user_id"])
    return row


@router.get("/{job_id}", response_model=ScheduledJobResponse)
async def get_job(
    job_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...exceptions import NotFoundException
    from ...repositories import scheduled_jobs as repo

    await assert_any_permission(current_user["user_id"], "schedule_view", "schedule_manage")
    row = await repo.get_scheduled_job(job_id)
    # 非授权跨用户读取统一返回 404，避免泄露任务是否存在
    if row is None or (
        not await can_view_all(current_user["user_id"]) and int(row["user_id"]) != int(current_user["user_id"])
    ):
        raise NotFoundException("scheduled_job", job_id)

    payload = dict(row)
    payload["command"] = mask_command_secrets(payload.get("command"))
    return payload


@router.patch("/{job_id}", response_model=ScheduledJobResponse)
async def update_job(
    request: Request,
    job_id: int,
    body: ScheduledJobUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "schedule_manage")

    from ...repositories import scheduled_jobs as repo

    kwargs = body.model_dump(exclude_unset=True)
    for k in ("overlap_policy",):
        if k in kwargs and hasattr(kwargs[k], "value"):
            kwargs[k] = kwargs[k].value
    row = await repo.update_scheduled_job(job_id, **kwargs)

    # 同步 scheduler
    try:
        from ...services import scheduler_service as svc

        await svc.register_job(row)
    except Exception as exc:
        logger.warning("Cannot update scheduler for scheduled job %s: %s", job_id, exc)

    await _audit(request, "scheduled_job.update", job_id, current_user["user_id"])
    return row


@router.delete("/{job_id}", status_code=204)
async def delete_job(
    request: Request,
    job_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> None:
    await assert_permission(current_user["user_id"], "schedule_manage")

    from ...repositories import scheduled_jobs as repo

    await repo.soft_delete_scheduled_job(job_id)

    try:
        from ...services import scheduler_service as svc

        await svc.unregister_job(job_id)
    except Exception:
        pass

    await _audit(request, "scheduled_job.delete", job_id, current_user["user_id"])


# ---------------------------------------------------------------------------
# 立即触发
# ---------------------------------------------------------------------------


@router.post("/{job_id}/trigger")
async def trigger_now(
    request: Request,
    job_id: int,
    body: ImmediateTriggerRequest,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "schedule_manage")

    from ...services import scheduler_service as svc

    job_exec_id = await svc.trigger_job_now(job_id, force=body.force)

    await _audit(request, "scheduled_job.trigger", job_id, current_user["user_id"])
    return {"job_execution_id": job_exec_id}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _audit(request: Request, action: str, obj_id: int, user_id: int) -> None:
    try:
        from ...repositories import audit_logs as audit_repo

        await audit_repo.log_event(
            action=action,
            object_type="scheduled_job",
            object_id=str(obj_id),
            result="success",
            user_id=user_id,
            trace_id=deps.get_trace_id(request),
        )
    except Exception as exc:
        logger.debug("audit write failed: %s", exc)
