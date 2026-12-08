"""用户和角色 Repository —— 纯参数化 SQL。

业务代码禁止在此文件中实现业务逻辑、权限判断或事务控制；
那属于 Service 的职责。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..db.pool import get_pool

if TYPE_CHECKING:
    import asyncpg

logger = logging.getLogger("sshops.repositories.users")


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


async def create_user(
    username: str,
    password_hash: str,
    email: str | None = None,
    full_name: str | None = None,
    *,
    connection: asyncpg.Connection | None = None,
) -> asyncpg.Record:
    """创建用户。"""
    pool = get_pool()
    sql = """
        INSERT INTO users (username, password_hash, email, full_name)
        VALUES ($1, $2, $3, $4)
        RETURNING id, username, email, full_name, is_active, created_at, updated_at
    """
    if connection is not None:
        return await connection.fetchrow(sql, username, password_hash, email, full_name)
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, username, password_hash, email, full_name)


async def get_user_by_id(user_id: int) -> asyncpg.Record | None:
    pool = get_pool()
    sql = "SELECT * FROM users WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, user_id)


async def get_user_by_username(username: str) -> asyncpg.Record | None:
    pool = get_pool()
    sql = "SELECT * FROM users WHERE username = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, username)


async def update_user(user_id: int, **fields: object) -> asyncpg.Record | None:
    """更新用户字段。**fields 是 key-value 对。"""
    if not fields:
        return await get_user_by_id(user_id)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields, start=1))
    set_clause += ", updated_at = NOW()"
    values = list(fields.values()) + [user_id]
    pool = get_pool()
    sql = f"UPDATE users SET {set_clause} WHERE id = ${len(values)} AND deleted_at IS NULL RETURNING *"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, *values)


async def update_last_login(user_id: int) -> None:
    pool = get_pool()
    sql = "UPDATE users SET last_login_at = NOW() WHERE id = $1"
    async with pool.acquire() as conn:
        await conn.execute(sql, user_id)


async def soft_delete_user(user_id: int) -> bool:
    pool = get_pool()
    sql = "UPDATE users SET deleted_at = NOW() WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        result = await conn.execute(sql, user_id)
        return result == "UPDATE 1"


async def count_active_users() -> int:
    pool = get_pool()
    sql = "SELECT COUNT(*) FROM users WHERE is_active = TRUE AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        val = await conn.fetchval(sql)
        return int(val or 0)


async def list_users(
    *,
    limit: int = 100,
    offset: int = 0,
    search: str | None = None,
) -> list[asyncpg.Record]:
    pool = get_pool()
    if search:
        sql = """
            SELECT * FROM users
            WHERE deleted_at IS NULL
              AND (username ILIKE $1 OR full_name ILIKE $1 OR email ILIKE $1)
            ORDER BY id ASC
            LIMIT $2 OFFSET $3
        """
        async with pool.acquire() as conn:
            return await conn.fetch(sql, f"%{search}%", limit, offset)
    sql = """
        SELECT * FROM users
        WHERE deleted_at IS NULL
        ORDER BY id ASC
        LIMIT $1 OFFSET $2
    """
    async with pool.acquire() as conn:
        return await conn.fetch(sql, limit, offset)


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------


async def get_role_by_id(role_id: int) -> asyncpg.Record | None:
    pool = get_pool()
    sql = "SELECT * FROM roles WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, role_id)


async def get_role_by_name(name: str) -> asyncpg.Record | None:
    pool = get_pool()
    sql = "SELECT * FROM roles WHERE name = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, name)


async def list_roles() -> list[asyncpg.Record]:
    pool = get_pool()
    sql = "SELECT * FROM roles WHERE deleted_at IS NULL ORDER BY id ASC"
    async with pool.acquire() as conn:
        return await conn.fetch(sql)


async def create_role(
    name: str,
    description: str | None = None,
    *,
    connection: asyncpg.Connection | None = None,
) -> asyncpg.Record:
    pool = get_pool()
    sql = """
        INSERT INTO roles (name, description) VALUES ($1, $2)
        RETURNING id, name, description, is_system, created_at, updated_at
    """
    if connection is not None:
        return await connection.fetchrow(sql, name, description)
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, name, description)


# ---------------------------------------------------------------------------
# User-Role 关联
# ---------------------------------------------------------------------------


async def assign_role_to_user(
    user_id: int,
    role_id: int,
    assigned_by_id: int | None = None,
    *,
    connection: asyncpg.Connection | None = None,
) -> None:
    pool = get_pool()
    sql = """
        INSERT INTO user_roles (user_id, role_id, assigned_by_id)
        VALUES ($1, $2, $3)
        ON CONFLICT (user_id, role_id) DO NOTHING
    """
    if connection is not None:
        await connection.execute(sql, user_id, role_id, assigned_by_id)
    else:
        async with pool.acquire() as conn:
            await conn.execute(sql, user_id, role_id, assigned_by_id)


async def remove_role_from_user(user_id: int, role_id: int) -> None:
    pool = get_pool()
    sql = "DELETE FROM user_roles WHERE user_id = $1 AND role_id = $2"
    async with pool.acquire() as conn:
        await conn.execute(sql, user_id, role_id)


async def get_user_roles(user_id: int) -> list[asyncpg.Record]:
    """获取用户的所有角色（含 deleted_at IS NULL 过滤）。"""
    pool = get_pool()
    sql = """
        SELECT r.* FROM roles r
        JOIN user_roles ur ON ur.role_id = r.id
        WHERE ur.user_id = $1 AND r.deleted_at IS NULL
    """
    async with pool.acquire() as conn:
        return await conn.fetch(sql, user_id)


async def count_users_with_role(role_id: int) -> int:
    pool = get_pool()
    sql = "SELECT COUNT(*) FROM user_roles WHERE role_id = $1"
    async with pool.acquire() as conn:
        val = await conn.fetchval(sql, role_id)
        return int(val or 0)


async def has_role(user_id: int, role_name: str) -> bool:
    pool = get_pool()
    sql = """
        SELECT 1 FROM user_roles ur
        JOIN roles r ON r.id = ur.role_id
        WHERE ur.user_id = $1 AND r.name = $2 AND r.deleted_at IS NULL
        LIMIT 1
    """
    async with pool.acquire() as conn:
        val = await conn.fetchval(sql, user_id, role_name)
        return val is not None


async def is_last_admin(user_id: int) -> bool:
    """检查是否是最后一个 super_admin。"""
    pool = get_pool()
    sql = """
        SELECT COUNT(*) FROM user_roles ur
        JOIN roles r ON r.id = ur.role_id
        WHERE r.name = 'super_admin' AND r.deleted_at IS NULL
    """
    async with pool.acquire() as conn:
        total = int(await conn.fetchval(sql) or 0)
        other_sql = sql + " AND ur.user_id != $1"
        others = int(await conn.fetchval(other_sql, user_id) or 0)
        return total == 1 and others == 0


# ---------------------------------------------------------------------------
# RBAC 权限
# ---------------------------------------------------------------------------


async def grant_permission(
    role_id: int,
    operation_type: str,
    asset_group_id: int | None = None,
    *,
    connection: asyncpg.Connection | None = None,
) -> None:
    pool = get_pool()
    sql = """
        INSERT INTO role_asset_group_permissions (role_id, asset_group_id, operation_type)
        VALUES ($1, $2, $3)
        ON CONFLICT (role_id, asset_group_id, operation_type) DO NOTHING
    """
    if connection is not None:
        await connection.execute(sql, role_id, asset_group_id, operation_type)
    else:
        async with pool.acquire() as conn:
            await conn.execute(sql, role_id, asset_group_id, operation_type)


async def revoke_permission(role_id: int, operation_type: str, asset_group_id: int | None = None) -> None:
    pool = get_pool()
    if asset_group_id is None:
        sql = "DELETE FROM role_asset_group_permissions WHERE role_id = $1 AND operation_type = $2 AND asset_group_id IS NULL"
        args: tuple = (role_id, operation_type)
    else:
        sql = "DELETE FROM role_asset_group_permissions WHERE role_id = $1 AND operation_type = $2 AND asset_group_id = $3"
        args = (role_id, operation_type, asset_group_id)
    async with pool.acquire() as conn:
        await conn.execute(sql, *args)


async def user_has_permission(
    user_id: int,
    operation_type: str,
    asset_group_id: int | None = None,
) -> bool:
    """检查用户对某操作+资产组的权限（子树继承语义）。

    通配规则：
    - role_asset_group_permissions.asset_group_id = NULL → 所有资产组
    - 非 NULL → 该组及其所有祖先组授权均生效（即授权某组包含其全部子孙组）
    - asset_group_id IS NULL（未分组资产）→ 仅全局授权可命中
    - super_admin 角色 → 所有操作
    """
    pool = get_pool()
    sql = """
        WITH RECURSIVE chain AS (
            SELECT id, parent_id FROM asset_groups WHERE id = $3
            UNION ALL
            SELECT g.id, g.parent_id
            FROM asset_groups g JOIN chain c ON g.id = c.parent_id
            WHERE g.deleted_at IS NULL
        )
        SELECT 1 FROM user_roles ur
        JOIN roles r ON r.id = ur.role_id
        JOIN role_asset_group_permissions p ON p.role_id = r.id
        WHERE ur.user_id = $1
          AND r.deleted_at IS NULL
          AND p.operation_type = $2
          AND (
              p.asset_group_id IS NULL
              OR p.asset_group_id IN (SELECT id FROM chain)
              OR EXISTS (
                  SELECT 1 FROM roles r2
                  JOIN user_roles ur2 ON ur2.role_id = r2.id
                  WHERE ur2.user_id = ur.user_id AND r2.name = 'super_admin'
              )
          )
        LIMIT 1
    """
    async with pool.acquire() as conn:
        val = await conn.fetchval(sql, user_id, operation_type, asset_group_id)
        return val is not None


async def user_has_any_permission(user_id: int, operation_types: list[str]) -> bool:
    """用户是否拥有任一操作权限（不限定资产组，含全局与组级授权）。

    用于读端点/预览的“功能可用性”检查；具体数据范围由 scope 过滤，
    不能用 `user_has_permission(op)` 判断——那会要求全局 NULL 授权，
    导致仅组级授权的用户被误拒。
    """
    if not operation_types:
        return False
    pool = get_pool()
    sql = """
        SELECT 1 FROM user_roles ur
        JOIN roles r ON r.id = ur.role_id
        LEFT JOIN role_asset_group_permissions p
               ON p.role_id = r.id AND p.operation_type = ANY($2::text[])
        WHERE ur.user_id = $1
          AND r.deleted_at IS NULL
          AND (p.id IS NOT NULL OR r.name = 'super_admin')
        LIMIT 1
    """
    async with pool.acquire() as conn:
        val = await conn.fetchval(sql, user_id, operation_types)
        return val is not None


async def user_has_global_permission(user_id: int, operation_type: str) -> bool:
    """是否存在全局授权（asset_group_id IS NULL）或 super_admin。"""
    pool = get_pool()
    sql = """
        SELECT 1 FROM user_roles ur
        JOIN roles r ON r.id = ur.role_id AND r.deleted_at IS NULL
        LEFT JOIN role_asset_group_permissions p
               ON p.role_id = r.id AND p.operation_type = $2 AND p.asset_group_id IS NULL
        WHERE ur.user_id = $1
          AND (p.id IS NOT NULL OR r.name = 'super_admin')
        LIMIT 1
    """
    async with pool.acquire() as conn:
        val = await conn.fetchval(sql, user_id, operation_type)
        return val is not None


async def get_user_permissions(user_id: int) -> list[asyncpg.Record]:
    """返回用户的所有 (role, asset_group, operation) 三元组。"""
    pool = get_pool()
    sql = """
        SELECT DISTINCT r.name AS role_name, p.asset_group_id, p.operation_type
        FROM user_roles ur
        JOIN roles r ON r.id = ur.role_id
        JOIN role_asset_group_permissions p ON p.role_id = r.id
        WHERE ur.user_id = $1 AND r.deleted_at IS NULL
        ORDER BY role_name, asset_group_id NULLS FIRST, operation_type
    """
    async with pool.acquire() as conn:
        return await conn.fetch(sql, user_id)


async def list_role_permissions(role_id: int) -> list[asyncpg.Record]:
    """返回某个角色已授予的 (asset_group_id, operation_type) 列表。"""
    pool = get_pool()
    sql = """
        SELECT asset_group_id, operation_type
        FROM role_asset_group_permissions
        WHERE role_id = $1
        ORDER BY asset_group_id NULLS FIRST, operation_type
    """
    async with pool.acquire() as conn:
        return await conn.fetch(sql, role_id)


async def update_role(role_id: int, **fields: object) -> asyncpg.Record | None:
    """更新角色（仅 description，系统角色也可改描述）。"""
    if not fields:
        return await get_role_by_id(role_id)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields, start=1))
    values = list(fields.values()) + [role_id]
    pool = get_pool()
    sql = f"UPDATE roles SET {set_clause} WHERE id = ${len(values)} AND deleted_at IS NULL RETURNING *"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, *values)


async def soft_delete_role(role_id: int) -> bool:
    """软删除角色。系统角色禁止删除。"""
    pool = get_pool()
    sql = "UPDATE roles SET deleted_at = NOW() WHERE id = $1 AND is_system = FALSE AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        result = await conn.execute(sql, role_id)
        return result == "UPDATE 1"
