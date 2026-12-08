"""Script Library Repository —— script_library + script_versions。"""

from __future__ import annotations

import logging
from typing import Any

from ..db.pool import get_pool

logger = logging.getLogger("sshops.repositories.scripts")


async def create_script(
    *,
    name: str,
    description: str | None = None,
    parameters: list[dict[str, Any]] | None = None,
    content: str,
    change_summary: str | None = None,
    created_by_id: int | None = None,
    connection: Any = None,
) -> Any:
    pool = get_pool()
    conn = connection or await pool.acquire()
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                INSERT INTO script_library (name, description, parameters, latest_version, created_by_id)
                VALUES ($1, $2, $3::jsonb, 1, $4)
                RETURNING id, name, description, parameters, latest_version, enabled, created_by_id, created_at, updated_at
                """,
                name,
                description,
                parameters or [],
                created_by_id,
            )
            await conn.fetchrow(
                """
                INSERT INTO script_versions (script_id, version, content, change_summary, created_by_id)
                VALUES ($1, 1, $2, $3, $4)
                """,
                row["id"],
                content,
                change_summary,
                created_by_id,
            )
            return row
    finally:
        if connection is None:
            await pool.release(conn)


async def list_scripts(
    *,
    enabled_only: bool = False,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[Any]:
    conditions: list[str] = ["deleted_at IS NULL"]
    args: list[Any] = []
    idx = 1
    if enabled_only:
        conditions.append("enabled = TRUE")
    if search:
        conditions.append(f"name ILIKE ${idx}")
        args.append(f"%{search}%")
        idx += 1

    where = f"WHERE {' AND '.join(conditions)}"
    args.extend([limit, offset])
    sql = f"""
        SELECT id, name, description, parameters, latest_version, enabled, created_by_id, created_at, updated_at
        FROM script_library
        {where}
        ORDER BY id DESC
        LIMIT ${idx} OFFSET ${idx + 1}
    """
    conn = await get_pool().acquire()
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await get_pool().release(conn)


async def get_script(script_id: int) -> Any:
    return await get_pool().fetchrow(
        "SELECT id, name, description, parameters, latest_version, enabled, created_by_id, created_at, updated_at "
        "FROM script_library WHERE id = $1 AND deleted_at IS NULL",
        script_id,
    )


async def update_script(script_id: int, **fields: Any) -> Any:
    if not fields:
        return await get_script(script_id)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields.keys(), start=1))
    args = list(fields.values()) + [script_id]
    sql = (
        f"UPDATE script_library SET {set_clause}, updated_at = NOW() WHERE id = ${len(args)} AND deleted_at IS NULL "
        "RETURNING id, name, description, parameters, latest_version, enabled, created_by_id, created_at, updated_at"
    )
    conn = await get_pool().acquire()
    try:
        return await conn.fetchrow(sql, *args)
    finally:
        await get_pool().release(conn)


async def soft_delete_script(script_id: int) -> bool:
    conn = await get_pool().acquire()
    try:
        result = await conn.execute(
            "UPDATE script_library SET deleted_at = NOW(), enabled = FALSE WHERE id = $1 AND deleted_at IS NULL",
            script_id,
        )
        return "UPDATE 1" in result
    finally:
        await get_pool().release(conn)


# --- Script Versions ---


async def create_script_version(
    script_id: int,
    *,
    content: str,
    change_summary: str | None = None,
    created_by_id: int | None = None,
    connection: Any = None,
) -> Any:
    pool = get_pool()
    conn = connection or await pool.acquire()
    try:
        async with conn.transaction():
            # 锁行防并发
            await conn.fetchrow("SELECT 1 FROM script_library WHERE id = $1 FOR UPDATE", script_id)
            lib = await conn.fetchrow("SELECT latest_version FROM script_library WHERE id = $1", script_id)
            new_version = int(lib["latest_version"]) + 1

            version_row = await conn.fetchrow(
                """
                INSERT INTO script_versions (script_id, version, content, change_summary, created_by_id)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id, script_id, version, content, change_summary, created_by_id, created_at
                """,
                script_id,
                new_version,
                content,
                change_summary,
                created_by_id,
            )
            await conn.execute(
                "UPDATE script_library SET latest_version = $1, updated_at = NOW() WHERE id = $2",
                new_version,
                script_id,
            )
            return version_row
    finally:
        if connection is None:
            await pool.release(conn)


async def get_script_version(script_id: int, version: int | None = None) -> Any:
    """获取指定版本，或 latest_version（version=None 时）。"""
    if version is None:
        lib = await get_script(script_id)
        if lib is None:
            return None
        version = int(lib["latest_version"])

    return await get_pool().fetchrow(
        "SELECT id, script_id, version, content, change_summary, created_by_id, created_at "
        "FROM script_versions WHERE script_id = $1 AND version = $2",
        script_id,
        version,
    )


async def list_script_versions(script_id: int, limit: int = 50, offset: int = 0) -> list[Any]:
    return list(
        await get_pool().fetch(
            """
        SELECT id, script_id, version, content, change_summary, created_by_id, created_at
        FROM script_versions WHERE script_id = $1
        ORDER BY version DESC
        LIMIT $2 OFFSET $3
        """,
            script_id,
            limit,
            offset,
        )
    )
