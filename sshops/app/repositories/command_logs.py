"""Command Logs Repository —— append-only + 脱敏。

安全原则：
- command 字段写入前由上层 Service 脱敏（password / private_key / 敏感环境变量替换为 ***）
- 本 Repository 只做参数化写入，不做脱敏逻辑
"""

from __future__ import annotations

import logging
from typing import Any

from ..db.pool import get_pool

logger = logging.getLogger("sshops.repositories.command_logs")


async def insert_command_log(
    *,
    user_id: int | None = None,
    asset_id: int | None = None,
    session_id: str | None = None,
    command: str | None = None,  # 必须脱敏后传入
    risk_rule_id: int | None = None,
    risk_action: str | None = None,
    result_status: str | None = None,
    channel: str,  # ssh / telnet
    insecure_channel: bool = False,
    connection: Any = None,
) -> int:
    sql = """
        INSERT INTO command_logs
            (user_id, asset_id, session_id, command, risk_rule_id, risk_action,
             result_status, channel, insecure_channel)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        RETURNING id
    """
    pool = get_pool()
    conn = connection or await pool.acquire()
    try:
        row = await conn.fetchrow(
            sql,
            user_id,
            asset_id,
            session_id,
            command,
            risk_rule_id,
            risk_action,
            result_status,
            channel,
            insecure_channel,
        )
        return int(row["id"])
    finally:
        if connection is None:
            await pool.release(conn)


async def list_command_logs(
    *,
    user_id: int | None = None,
    asset_id: int | None = None,
    channel: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Any]:
    conditions: list[str] = []
    args: list[Any] = []
    idx = 1
    if user_id is not None:
        conditions.append(f"user_id = ${idx}")
        args.append(user_id)
        idx += 1
    if asset_id is not None:
        conditions.append(f"asset_id = ${idx}")
        args.append(asset_id)
        idx += 1
    if channel is not None:
        conditions.append(f"channel = ${idx}")
        args.append(channel)
        idx += 1

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"""
        SELECT id, user_id, asset_id, session_id, command, risk_rule_id, risk_action,
               result_status, channel, insecure_channel, executed_at
        FROM command_logs
        {where}
        ORDER BY executed_at DESC
        LIMIT ${idx} OFFSET ${idx + 1}
    """
    args.extend([limit, offset])
    conn = await get_pool().acquire()
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await get_pool().release(conn)
