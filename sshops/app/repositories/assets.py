"""资产 Repository —— 纯参数化 SQL。"""

from __future__ import annotations

import logging
from typing import Any

from ..db.pool import get_pool

logger = logging.getLogger("sshops.repositories.assets")


# ---------------------------------------------------------------------------
# Asset Groups
# ---------------------------------------------------------------------------


async def create_asset_group(
    name: str,
    parent_id: int | None = None,
    description: str | None = None,
) -> Any:
    pool = get_pool()
    sql = """
        INSERT INTO asset_groups (parent_id, name, description)
        VALUES ($1, $2, $3)
        RETURNING *
    """
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, parent_id, name, description)


async def get_asset_group(asset_group_id: int) -> Any:
    pool = get_pool()
    sql = "SELECT * FROM asset_groups WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, asset_group_id)


async def list_asset_groups(parent_id: int | None = None) -> list[Any]:
    """列出资产组。

    parent_id 不传时返回全部活动组（含子组），便于前端展示完整树并避免
    “子组不可见导致父组无法删除”；传 parent_id 时只返回该组的直接子组。
    """
    pool = get_pool()
    if parent_id is None:
        sql = """
            SELECT * FROM asset_groups WHERE deleted_at IS NULL
            ORDER BY parent_id NULLS FIRST, name ASC
        """
        args: tuple = ()
    else:
        sql = """
            SELECT * FROM asset_groups WHERE parent_id = $1 AND deleted_at IS NULL
            ORDER BY name ASC
        """
        args = (parent_id,)
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *args)


async def get_group_depth(asset_group_id: int) -> int:
    """返回资产组自身深度（根=1）；组不存在或已删除返回 0。"""
    pool = get_pool()
    sql = """
        WITH RECURSIVE chain AS (
            SELECT id, parent_id, 1 AS depth
            FROM asset_groups WHERE id = $1 AND deleted_at IS NULL
            UNION ALL
            SELECT g.id, g.parent_id, c.depth + 1
            FROM asset_groups g JOIN chain c ON g.id = c.parent_id
            WHERE g.deleted_at IS NULL
              AND c.depth < 64  -- 防御异常父子环：递归必须有界
        )
        SELECT COALESCE(MAX(depth), 0) FROM chain
    """
    async with pool.acquire() as conn:
        return int(await conn.fetchval(sql, asset_group_id) or 0)


async def list_child_groups(asset_group_id: int) -> list[Any]:
    """返回直接子组（id + name），用于删除失败时明确提示阻塞项。"""
    pool = get_pool()
    sql = "SELECT id, name FROM asset_groups WHERE parent_id = $1 AND deleted_at IS NULL ORDER BY id ASC"
    async with pool.acquire() as conn:
        return await conn.fetch(sql, asset_group_id)


async def expand_group_ids(group_ids: list[int]) -> list[int]:
    """把资产组 id 展开为“自身 + 全部子孙组”。

    批量/定时任务选择父组时应覆盖子组资产，与组级授权的子树语义保持一致。
    """
    if not group_ids:
        return []
    pool = get_pool()
    sql = """
        WITH RECURSIVE sub AS (
            SELECT id FROM asset_groups
            WHERE id = ANY($1::bigint[]) AND deleted_at IS NULL
            UNION
            SELECT g.id
            FROM asset_groups g JOIN sub s ON g.parent_id = s.id
            WHERE g.deleted_at IS NULL
        )
        SELECT id FROM sub ORDER BY id ASC
    """
    async with pool.acquire() as conn:
        return [int(r["id"]) for r in await conn.fetch(sql, group_ids)]


async def list_visible_group_ids(user_id: int, operation_types: list[str]) -> list[int]:
    """返回用户经任一操作授权可写的资产组及其全部子孙组 id。

    - 仅统计非 NULL 授权（全局授权由调用方另行判断）；
    - 递归展开子树，父组软删除后其子组不再继承。
    """
    if not operation_types:
        return []
    pool = get_pool()
    sql = """
        WITH RECURSIVE grants AS (
            SELECT DISTINCT p.asset_group_id AS id
            FROM user_roles ur
            JOIN roles r ON r.id = ur.role_id AND r.deleted_at IS NULL
            JOIN role_asset_group_permissions p ON p.role_id = r.id
            WHERE ur.user_id = $1
              AND p.operation_type = ANY($2::text[])
              AND p.asset_group_id IS NOT NULL
            UNION
            SELECT g.id
            FROM asset_groups g JOIN grants gr ON g.parent_id = gr.id
            WHERE g.deleted_at IS NULL
        )
        SELECT id FROM grants ORDER BY id ASC
    """
    async with pool.acquire() as conn:
        return [int(r["id"]) for r in await conn.fetch(sql, user_id, operation_types)]


async def list_visible_groups(user_id: int, operation_types: list[str]) -> list[Any]:
    """返回用户可见的资产组：授权子树 + 祖先链。

    每行额外带 `inherited` 标记：True 表示该节点只是用于展示层级的祖先，
    不在用户授权范围内，写操作应拒绝。全局授权由调用方直接返回全部组。
    """
    if not operation_types:
        return []
    pool = get_pool()
    sql = """
        WITH RECURSIVE grants AS (
            SELECT DISTINCT p.asset_group_id AS id
            FROM user_roles ur
            JOIN roles r ON r.id = ur.role_id AND r.deleted_at IS NULL
            JOIN role_asset_group_permissions p ON p.role_id = r.id
            WHERE ur.user_id = $1
              AND p.operation_type = ANY($2::text[])
              AND p.asset_group_id IS NOT NULL
        ),
        subtree AS (
            SELECT id FROM grants
            UNION
            SELECT g.id
            FROM asset_groups g JOIN subtree s ON g.parent_id = s.id
            WHERE g.deleted_at IS NULL
        ),
        ancestors AS (
            SELECT g.parent_id AS id
            FROM asset_groups g JOIN subtree s ON g.id = s.id
            WHERE g.parent_id IS NOT NULL
            UNION
            SELECT g.parent_id
            FROM asset_groups g JOIN ancestors a ON g.id = a.id
            WHERE g.parent_id IS NOT NULL
        )
        SELECT g.*, (g.id NOT IN (SELECT id FROM subtree)) AS inherited
        FROM asset_groups g
        WHERE g.deleted_at IS NULL
          AND (g.id IN (SELECT id FROM subtree) OR g.id IN (SELECT id FROM ancestors))
        ORDER BY g.parent_id NULLS FIRST, g.name ASC
    """
    async with pool.acquire() as conn:
        return list(await conn.fetch(sql, user_id, operation_types))


async def update_asset_group(asset_group_id: int, **fields: Any) -> Any:
    if not fields:
        return await get_asset_group(asset_group_id)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields, start=1))
    set_clause += ", updated_at = NOW()"
    values = list(fields.values()) + [asset_group_id]
    pool = get_pool()
    sql = f"UPDATE asset_groups SET {set_clause} WHERE id = ${len(values)} AND deleted_at IS NULL RETURNING *"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, *values)


async def soft_delete_asset_group(asset_group_id: int) -> bool:
    pool = get_pool()
    sql = "UPDATE asset_groups SET deleted_at = NOW() WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        result = await conn.execute(sql, asset_group_id)
        return result == "UPDATE 1"


async def count_children_groups(asset_group_id: int) -> int:
    pool = get_pool()
    sql = "SELECT COUNT(*) FROM asset_groups WHERE parent_id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return int(await conn.fetchval(sql, asset_group_id) or 0)


async def count_assets_in_group(asset_group_id: int) -> int:
    pool = get_pool()
    sql = "SELECT COUNT(*) FROM assets WHERE group_id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return int(await conn.fetchval(sql, asset_group_id) or 0)


# ---------------------------------------------------------------------------
# Assets
# ---------------------------------------------------------------------------


async def create_asset(
    *,
    name: str,
    port: int,
    ci_type: str,
    protocol_pref: str = "ssh",
    allow_telnet: bool = False,
    ip: str | None = None,
    hostname: str | None = None,
    vendor: str | None = None,
    model: str | None = None,
    group_id: int | None = None,
    credential_id: int | None = None,
    tags: list[str] | None = None,
    created_by_id: int | None = None,
    connection: Any = None,
) -> Any:
    pool = get_pool()
    sql = """
        INSERT INTO assets (
            name, ip, hostname, port, ci_type, vendor, model,
            protocol_pref, allow_telnet, group_id, credential_id, tags, created_by_id
        ) VALUES ($1,$2::inet,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12::jsonb,$13)
        RETURNING *
    """
    tag_json = tags or []
    if connection is not None:
        return await connection.fetchrow(
            sql,
            name,
            ip,
            hostname,
            port,
            ci_type,
            vendor,
            model,
            protocol_pref,
            allow_telnet,
            group_id,
            credential_id,
            tag_json,
            created_by_id,
        )
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            sql,
            name,
            ip,
            hostname,
            port,
            ci_type,
            vendor,
            model,
            protocol_pref,
            allow_telnet,
            group_id,
            credential_id,
            tag_json,
            created_by_id,
        )


async def get_asset(asset_id: int) -> Any:
    pool = get_pool()
    sql = "SELECT * FROM assets WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, asset_id)


async def update_asset(asset_id: int, **fields: Any) -> Any:
    """更新资产。返回更新后的记录。

    **fields 包含要修改的字段（可接受 None 作为显式清除标记）。
    """
    if not fields:
        return await get_asset(asset_id)
    set_clause = ", ".join(f"{k} = ${i}" for i, k in enumerate(fields, start=1))
    set_clause += ", updated_at = NOW()"
    values = list(fields.values()) + [asset_id]
    pool = get_pool()
    sql = f"UPDATE assets SET {set_clause} WHERE id = ${len(values)} AND deleted_at IS NULL RETURNING *"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, *values)


async def soft_delete_asset(asset_id: int) -> bool:
    pool = get_pool()
    sql = "UPDATE assets SET deleted_at = NOW() WHERE id = $1 AND deleted_at IS NULL"
    async with pool.acquire() as conn:
        result = await conn.execute(sql, asset_id)
        return result == "UPDATE 1"


async def list_assets(
    *,
    group_id: int | None = None,
    ci_type: str | None = None,
    status: str | None = None,
    search: str | None = None,
    tag: str | None = None,
    tags: list[str] | None = None,
    asset_ids: list[int] | None = None,
    limit: int = 100,
    offset: int = 0,
    visible_group_ids: list[int] | None = None,
) -> list[Any]:
    """多条件查询资产。

    visible_group_ids 非 None 时只返回这些组内的资产（组级授权 scope）；
    未分组资产（group_id IS NULL）不会命中，符合“仅全局授权可见”的规则。

    tags/asset_ids 支持多值下推到 SQL：批量目标解析必须在数据库层完成过滤，
    否则先 LIMIT 再 Python 过滤会漏掉后续页的匹配资产（静默少跑）。
    """
    conditions: list[str] = ["deleted_at IS NULL"]
    args: list[Any] = []

    if group_id is not None:
        conditions.append(f"group_id = ${len(args) + 1}")
        args.append(group_id)
    if visible_group_ids is not None:
        conditions.append(f"group_id = ANY(${len(args) + 1})")
        args.append(visible_group_ids)
    if asset_ids is not None:
        if not asset_ids:
            return []
        conditions.append(f"id = ANY(${len(args) + 1})")
        args.append(asset_ids)
    if ci_type is not None:
        conditions.append(f"ci_type = ${len(args) + 1}")
        args.append(ci_type)
    if status is not None:
        conditions.append(f"status = ${len(args) + 1}")
        args.append(status)
    if search:
        like = f"%{search}%"
        conditions.append(
            f"(name ILIKE ${len(args) + 1} OR hostname ILIKE ${len(args) + 2} OR CAST(ip AS TEXT) ILIKE ${len(args) + 3})"
        )
        args.extend([like, like, like])
    if tag:
        # jsonb 的 ? 运算符判断数组/对象中是否存在指定字符串；占位符不能写成字面量
        conditions.append(f"tags ? ${len(args) + 1}")
        args.append(tag)
    if tags:
        # 多标签 AND 语义：每台资产必须同时包含全部标签
        for t in tags:
            conditions.append(f"tags ? ${len(args) + 1}")
            args.append(t)

    where = "WHERE " + " AND ".join(conditions)
    pool = get_pool()
    sql = f"""
        SELECT * FROM assets {where}
        ORDER BY id ASC
        LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
    """
    args.extend([limit, offset])
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *args)


async def count_assets(
    *,
    group_id: int | None = None,
    ci_type: str | None = None,
    tag: str | None = None,
) -> int:
    conditions: list[str] = ["deleted_at IS NULL"]
    args: list[Any] = []
    if group_id is not None:
        conditions.append(f"group_id = ${len(args) + 1}")
        args.append(group_id)
    if ci_type is not None:
        conditions.append(f"ci_type = ${len(args) + 1}")
        args.append(ci_type)
    if tag:
        # jsonb 的 ? 运算符判断数组/对象中是否存在指定字符串；占位符不能写成字面量
        conditions.append(f"tags ? ${len(args) + 1}")
        args.append(tag)
    where = "WHERE " + " AND ".join(conditions)
    pool = get_pool()
    sql = f"SELECT COUNT(*) FROM assets {where}"
    async with pool.acquire() as conn:
        return int(await conn.fetchval(sql, *args) or 0)


# ---------------------------------------------------------------------------
# Asset Relations —— 递归 CTE 防循环
# ---------------------------------------------------------------------------


async def has_relation(from_id: int, to_id: int, relation_type: str, *, connection: Any = None) -> bool:
    pool = get_pool()
    sql = """
        SELECT 1 FROM asset_relations
        WHERE from_asset_id = $1 AND to_asset_id = $2 AND relation_type = $3
        LIMIT 1
    """
    if connection is not None:
        return (await connection.fetchval(sql, from_id, to_id, relation_type)) is not None
    async with pool.acquire() as conn:
        return (await conn.fetchval(sql, from_id, to_id, relation_type)) is not None


async def is_cyclic_new_relation(new_from: int, new_to: int) -> bool:
    """检查 new_from → new_to 是否会形成环。

    逻辑：原来图中有没有 to→from 的路径？有就会有环。
    用递归 CTE 从 to 开始搜索，看能不能到达 from。
    """
    pool = get_pool()
    sql = """
        WITH RECURSIVE reachable(asset_id, depth) AS (
            SELECT id, 1 FROM assets WHERE id = $1  -- 起点: new_to
            UNION ALL
            SELECT r.to_asset_id, r2.depth + 1
            FROM asset_relations r
            JOIN reachable r2 ON r.from_asset_id = r2.asset_id
            WHERE r2.depth < 32  -- 防止异常图无限递归
        )
        SELECT 1 FROM reachable WHERE asset_id = $2 LIMIT 1  -- 看能不能到达 new_from
    """
    async with pool.acquire() as conn:
        val = await conn.fetchval(sql, new_to, new_from)
        return val is not None


async def create_asset_relation(
    from_id: int,
    to_id: int,
    relation_type: str,
    *,
    connection: Any = None,
) -> Any:
    pool = get_pool()
    sql = """
        INSERT INTO asset_relations (from_asset_id, to_asset_id, relation_type)
        VALUES ($1, $2, $3)
        ON CONFLICT (from_asset_id, to_asset_id, relation_type) DO NOTHING
        RETURNING *
    """
    if connection is not None:
        return await connection.fetchrow(sql, from_id, to_id, relation_type)
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, from_id, to_id, relation_type)


async def get_asset_relation(relation_id: int) -> Any:
    pool = get_pool()
    sql = "SELECT * FROM asset_relations WHERE id = $1"
    async with pool.acquire() as conn:
        return await conn.fetchrow(sql, relation_id)


async def delete_asset_relation(relation_id: int) -> bool:
    pool = get_pool()
    sql = "DELETE FROM asset_relations WHERE id = $1"
    async with pool.acquire() as conn:
        result = await conn.execute(sql, relation_id)
        return result == "DELETE 1"


async def list_asset_relations(asset_id: int, direction: str = "out") -> list[Any]:
    pool = get_pool()
    if direction == "out":
        sql = "SELECT * FROM asset_relations WHERE from_asset_id = $1"
    elif direction == "in":
        sql = "SELECT * FROM asset_relations WHERE to_asset_id = $1"
    else:
        sql = """
            SELECT * FROM asset_relations
            WHERE from_asset_id = $1 OR to_asset_id = $1
        """
    async with pool.acquire() as conn:
        return await conn.fetch(sql, asset_id)


# ---------------------------------------------------------------------------
# Asset Versions —— 变更记录
# ---------------------------------------------------------------------------


async def record_asset_version(
    asset_id: int,
    before_snapshot: dict,
    after_snapshot: dict,
    diff: dict,
    changed_by_id: int | None = None,
    change_reason: str | None = None,
    *,
    connection: Any = None,
) -> Any:
    pool = get_pool()
    sql = """
        INSERT INTO asset_versions (
            asset_id, changed_by_id, change_reason,
            before_snapshot, after_snapshot, diff
        ) VALUES ($1,$2,$3,$4::jsonb,$5::jsonb,$6::jsonb)
        RETURNING *
    """
    if connection is not None:
        return await connection.fetchrow(
            sql,
            asset_id,
            changed_by_id,
            change_reason,
            before_snapshot,
            after_snapshot,
            diff,
        )
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            sql,
            asset_id,
            changed_by_id,
            change_reason,
            before_snapshot,
            after_snapshot,
            diff,
        )


async def list_asset_versions(asset_id: int, limit: int = 50, offset: int = 0) -> list[Any]:
    pool = get_pool()
    sql = """
        SELECT * FROM asset_versions
        WHERE asset_id = $1
        ORDER BY created_at DESC
        LIMIT $2 OFFSET $3
    """
    async with pool.acquire() as conn:
        return await conn.fetch(sql, asset_id, limit, offset)
