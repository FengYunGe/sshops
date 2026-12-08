"""Command Rules Repository —— 纯参数化 SQL。"""

from __future__ import annotations

import logging
from typing import Any

from ..db.pool import get_pool

logger = logging.getLogger("sshops.repositories.command_rules")


async def create_command_rule(
    *,
    name: str,
    action: str,
    pattern: str,
    description: str | None = None,
    scope: str = "all",
    enabled: bool = True,
    created_by_id: int | None = None,
    connection: Any = None,
) -> Any:
    sql = """
        INSERT INTO command_rules (name, action, pattern, description, scope, enabled, created_by_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        RETURNING id, name, action, pattern, description, scope, enabled, created_by_id, created_at, updated_at
    """
    pool = get_pool()
    conn = connection or await pool.acquire()
    try:
        return await conn.fetchrow(sql, name, action, pattern, description, scope, enabled, created_by_id)
    finally:
        if connection is None:
            await pool.release(conn)


async def list_command_rules(
    *,
    scope: str | None = None,
    enabled_only: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> list[Any]:
    conditions: list[str] = []
    args: list[Any] = []
    idx = 1
    if scope is not None:
        conditions.append(f"scope = ${idx}")
        args.append(scope)
        idx += 1
    if enabled_only:
        conditions.append("enabled = TRUE")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"""
        SELECT id, name, action, pattern, description, scope, enabled, created_by_id, created_at, updated_at
        FROM command_rules
        {where}
        ORDER BY id DESC
        LIMIT ${idx} OFFSET ${idx + 1}
    """
    args.extend([limit, offset])
    conn = await get_pool().acquire()
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await get_pool().release(conn)


async def get_command_rule(rule_id: int) -> Any:
    return await get_pool().fetchrow(
        "SELECT id, name, action, pattern, description, scope, enabled, created_by_id, created_at, updated_at "
        "FROM command_rules WHERE id = $1",
        rule_id,
    )


async def list_enabled_rules_for_scope(scope: str) -> list[Any]:
    """按 scope 获取启用的规则（scope='all' 的也一起返回）。"""
    sql = """
        SELECT id, name, action, pattern, scope
        FROM command_rules
        WHERE enabled = TRUE AND (scope = 'all' OR scope = $1)
        ORDER BY id ASC
    """
    conn = await get_pool().acquire()
    try:
        return list(await conn.fetch(sql, scope))
    finally:
        await get_pool().release(conn)


async def update_command_rule(rule_id: int, **fields: Any) -> Any:
    if not fields:
        return await get_command_rule(rule_id)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields.keys(), start=1))
    args = list(fields.values()) + [rule_id]
    sql = (
        f"UPDATE command_rules SET {set_clause}, updated_at = NOW() WHERE id = ${len(args)} "
        "RETURNING id, name, action, pattern, description, scope, enabled, created_by_id, created_at, updated_at"
    )
    conn = await get_pool().acquire()
    try:
        return await conn.fetchrow(sql, *args)
    finally:
        await get_pool().release(conn)


async def delete_command_rule(rule_id: int) -> bool:
    """真实删除命令规则。

    command_logs.risk_rule_id 为 ON DELETE SET NULL，删除后历史命令日志仍保留
    risk_action 文本，不影响审计完整性。
    """
    conn = await get_pool().acquire()
    try:
        result = await conn.execute("DELETE FROM command_rules WHERE id = $1", rule_id)
        return "DELETE 1" in result
    finally:
        await get_pool().release(conn)
