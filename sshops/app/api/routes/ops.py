"""运维只读指标路由。

仅管理员（user_manage 权限）可访问。返回进程内与数据库的运行指标，
用于容量评估、故障定位与生产巡检；不返回任何凭证、命令正文或用户隐私字段。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from .. import deps

router = APIRouter(prefix="/api/ops", tags=["ops"])


@router.get("/metrics")
async def get_metrics(_admin: None = Depends(deps.require_admin())) -> dict[str, Any]:
    from ...config import get_settings
    from ...connectors import ssh as ssh_connector
    from ...db.pool import get_pool, is_pool_initialized
    from ...repositories import bulk_jobs as job_repo
    from ...services import bulk_executor, retention_service, scheduler_service, terminal_service

    settings = get_settings()

    jobs_by_status = await job_repo.count_jobs_by_status()
    unreachable_24h = await job_repo.count_unreachable_targets(hours=24)

    db_pool: dict[str, Any] = {"initialized": False}
    if is_pool_initialized():
        pool = get_pool()
        db_pool = {
            "initialized": True,
            "size": pool.get_size(),
            "idle": pool.get_idle_size(),
            "min": pool.get_min_size(),
            "max": pool.get_max_size(),
        }

    sched = scheduler_service.get_scheduler()
    scheduler_info = {
        "running": bool(sched is not None and sched.running),
        "registered_jobs": len(sched.get_jobs()) if sched is not None else 0,
        "max_instances": settings.scheduler_max_instances,
        "coalesce": settings.scheduler_coalesce,
        "misfire_grace_seconds": settings.scheduler_misfire_grace_seconds,
    }

    recordings = await retention_service.get_recordings_usage()

    return {
        "bulk": {
            "running_jobs": bulk_executor.running_job_count(),
            "running_job_ids": bulk_executor.running_job_ids()[:100],
            "admission_slots_used": bulk_executor.admission_slots_used(),
            "max_running_jobs": settings.bulk_max_running_jobs,
            "max_concurrency": settings.bulk_max_concurrency,
            "background_tasks": bulk_executor.background_task_count(),
            "watchdog_alerts_total": bulk_executor.watchdog_alert_count(),
            "job_max_runtime_seconds": settings.bulk_job_max_runtime_seconds,
        },
        "jobs": {
            "by_status": jobs_by_status,
            "unreachable_targets_last_24h": unreachable_24h,
        },
        "db_pool": db_pool,
        "ssh_pool": ssh_connector.get_pool_stats(),
        "scheduler": scheduler_info,
        "terminal": {
            "active_sessions": terminal_service.active_session_count(),
            "max_sessions_per_user": settings.terminal_max_sessions_per_user,
            "max_sessions_total": settings.terminal_max_sessions_total,
        },
        "recordings": recordings,
        "retention": {
            "job_days": settings.retention_job_days,
            "job_max_rows": settings.retention_job_max_rows,
            "audit_days": settings.retention_audit_days,
            "audit_max_rows": settings.retention_audit_max_rows,
        },
    }
