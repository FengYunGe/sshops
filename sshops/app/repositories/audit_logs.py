"""审计日志 Repository —— 追加写入，不修改不删除。"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from ..db.pool import get_pool

if TYPE_CHECKING:
    import asyncpg

logger = logging.getLogger("sshops.repositories.audit_logs")


async def log_event(
    action: str,
    object_type: str,
    object_id: str | None = None,
    *,
    result: str = "success",
    user_id: int | None = None,
    trace_id: str | None = None,
    source_ip: str | None = None,
    risk_flags: list[str] | None = None,
    detail: dict[str, Any] | None = None,
    connection: asyncpg.Connection | None = None,
) -> None:
    """写入一条审计日志。

    本函数不抛出异常（审计失败不得阻塞业务流程）；错误只记应用日志。
    """
    pool = get_pool()
    trace_uuid: uuid.UUID | None
    try:
        trace_uuid = uuid.UUID(trace_id) if trace_id else uuid.uuid4()
    except ValueError:
        trace_uuid = uuid.uuid4()

    sql = """
        INSERT INTO audit_logs
            (trace_id, user_id, action, object_type, object_id, result,
             source_ip, risk_flags, detail)
        VALUES ($1, $2, $3, $4, $5, $6, $7::inet, $8, $9)
    """
    risk = risk_flags or []
    det = detail or {}

    try:
        if connection is not None:
            await connection.execute(
                sql,
                trace_uuid,
                user_id,
                action,
                object_type,
                object_id,
                result,
                source_ip,
                risk,
                det,
            )
        else:
            async with pool.acquire() as conn:
                await conn.execute(
                    sql,
                    trace_uuid,
                    user_id,
                    action,
                    object_type,
                    object_id,
                    result,
                    source_ip,
                    risk,
                    det,
                )
    except Exception:  # noqa: BLE001
        # 审计失败不得中断主流程
        logger.exception(
            "Failed to write audit log",
            extra={
                "action": action,
                "object_type": object_type,
                "user_id": user_id,
            },
        )


async def list_audit_logs(
    *,
    limit: int = 100,
    offset: int = 0,
    user_id: int | None = None,
    action: str | None = None,
    result: str | None = None,
    since: str | None = None,  # ISO timestamp
    until: str | None = None,
) -> list[asyncpg.Record]:
    """列出审计日志，支持多条件过滤。"""
    conditions: list[str] = []
    args: list[Any] = []

    if user_id is not None:
        conditions.append("user_id = $1")
        args.append(user_id)
    if action:
        conditions.append(f"action = ${len(args) + 1}")
        args.append(action)
    if result:
        conditions.append(f"result = ${len(args) + 1}")
        args.append(result)
    if since:
        conditions.append(f"created_at >= ${len(args) + 1}")
        args.append(since)
    if until:
        conditions.append(f"created_at <= ${len(args) + 1}")
        args.append(until)

    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    pool = get_pool()
    sql = f"""
        SELECT * FROM audit_logs
        {where}
        ORDER BY created_at DESC
        LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
    """
    args.extend([limit, offset])

    async with pool.acquire() as conn:
        return await conn.fetch(sql, *args)


async def count_audit_logs(
    *,
    user_id: int | None = None,
    action: str | None = None,
) -> int:
    conditions: list[str] = []
    args: list[Any] = []
    if user_id is not None:
        conditions.append("user_id = $1")
        args.append(user_id)
    if action:
        conditions.append(f"action = ${len(args) + 1}")
        args.append(action)
    where = "WHERE " + " AND ".join(conditions) if conditions else ""
    pool = get_pool()
    sql = f"SELECT COUNT(*) FROM audit_logs {where}"
    async with pool.acquire() as conn:
        return int(await conn.fetchval(sql, *args) or 0)
