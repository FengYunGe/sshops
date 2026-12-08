"""审计日志与命令日志查询 API —— 仅 audit_view 权限可访问（只读）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from ...repositories import audit_logs as audit_repo
from ...repositories import command_logs as cmd_log_repo
from .. import deps

router = APIRouter(prefix="/api", tags=["audit"])


def _serialize(row: Any) -> dict[str, Any]:
    d = dict(row)
    # asyncpg 返回的 UUID / datetime 由 FastAPI 序列化器处理
    return d


@router.get("/audit-logs")
async def list_audit_logs(
    user_id: int | None = None,
    action: str | None = None,
    result: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
    offset: int = 0,
    _: None = Depends(deps.require_audit()),
) -> Any:
    """审计日志（append-only，只读）。"""
    # DEF-04：分页硬上限
    from ...config import MAX_LIST_LIMIT

    limit = min(limit, MAX_LIST_LIMIT)
    rows = await audit_repo.list_audit_logs(
        user_id=user_id,
        action=action,
        result=result,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
    total = await audit_repo.count_audit_logs(user_id=user_id, action=action)
    return {"total": total, "items": [_serialize(r) for r in rows]}


@router.get("/command-logs")
async def list_command_logs(
    user_id: int | None = None,
    asset_id: int | None = None,
    channel: str | None = None,
    limit: int = 100,
    offset: int = 0,
    _: None = Depends(deps.require_audit()),
) -> Any:
    """命令日志（已脱敏）。"""
    # DEF-04：分页硬上限
    from ...config import MAX_LIST_LIMIT

    limit = min(limit, MAX_LIST_LIMIT)
    rows = await cmd_log_repo.list_command_logs(
        user_id=user_id,
        asset_id=asset_id,
        channel=channel,
        limit=limit,
        offset=offset,
    )
    return {"items": [_serialize(r) for r in rows]}


@router.get("/audit-logs/{log_id}")
async def get_audit_log(
    log_id: int,
    _: None = Depends(deps.require_audit()),
) -> Any:
    from ...db.pool import get_pool
    from ...exceptions import NotFoundException

    row = await get_pool().fetchrow("SELECT * FROM audit_logs WHERE id = $1", log_id)
    if row is None:
        raise NotFoundException("audit_log", log_id)
    return _serialize(row)
