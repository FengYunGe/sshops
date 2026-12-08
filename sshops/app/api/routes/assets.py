"""Asset API 路由 —— 资产 + 资产组 + 资产关系 + 变更历史。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from ...exceptions import NotFoundException, PermissionDeniedException
from ...schemas.cmdb import (
    AssetCreate,
    AssetGroupCreate,
    AssetGroupUpdate,
    AssetRelationCreate,
    AssetUpdate,
)
from ...services import asset_service
from ...services.auth import Scope, assert_any_permission, assert_permission, resolve_scope
from .. import deps

logger = __import__("logging").getLogger("sshops.api.assets")

router = APIRouter(prefix="/api/assets", tags=["assets"])
group_router = APIRouter(prefix="/api/asset-groups", tags=["assets"])


async def _asset_read_scope(current_user: dict[str, Any]) -> Scope:
    """读资产所需的 scope（asset_view 或 asset_manage 任一）。"""
    await assert_any_permission(current_user["user_id"], "asset_view", "asset_manage")
    return await resolve_scope(current_user["user_id"], "asset_view", "asset_manage")


async def _asset_write_scope(current_user: dict[str, Any]) -> Scope:
    """写资产所需的 scope（仅 asset_manage）。"""
    return await resolve_scope(current_user["user_id"], "asset_manage")


async def _group_scope(current_user: dict[str, Any]) -> Scope:
    """读写资产组所需的 scope（group_view 或 asset_manage 任一）。"""
    await assert_any_permission(current_user["user_id"], "group_view", "asset_manage")
    return await resolve_scope(current_user["user_id"], "group_view", "asset_manage")


def _tree_order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按父子关系输出树序，避免父组出现在子组之后。

    组数量有限，用内存拓扑排序；对环/孤立节点做兜底遍历，保证不丢数据。
    """
    by_id = {int(r["id"]): r for r in rows}
    children: dict[int, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for row in rows:
        parent_id = row.get("parent_id")
        if parent_id is not None and int(parent_id) in by_id and int(parent_id) != int(row["id"]):
            children.setdefault(int(parent_id), []).append(row)
        else:
            roots.append(row)

    ordered: list[dict[str, Any]] = []
    visited: set[int] = set()

    def walk(node: dict[str, Any]) -> None:
        node_id = int(node["id"])
        if node_id in visited:
            return
        visited.add(node_id)
        ordered.append(node)
        for child in sorted(children.get(node_id, []), key=lambda r: str(r.get("name") or "")):
            walk(child)

    for root in sorted(roots, key=lambda r: str(r.get("name") or "")):
        walk(root)
    for row in rows:  # 环或父组不可见时的兜底
        walk(row)
    return ordered


# ===================================================================
# Asset Groups
# ===================================================================


@group_router.post("")
async def create_group(
    request: Request,
    body: AssetGroupCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "group_manage")
    # asyncpg.Record 不能直接作为响应序列化（会抛异常导致“写成功却返回 500”），
    # 统一转 dict 后再返回。
    return dict(
        await asset_service.create_asset_group(
            name=body.name,
            parent_id=body.parent_id,
            description=body.description,
            user_id=current_user["user_id"],
            trace_id=deps.get_trace_id(request),
        )
    )


@group_router.get("")
async def list_groups(
    parent_id: int | None = None,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    scope = await _group_scope(current_user)
    if scope.has_global:
        return _tree_order([dict(row) for row in await asset_repo.list_asset_groups(parent_id)])

    rows = await asset_repo.list_visible_groups(current_user["user_id"], ["group_view", "asset_manage"])
    grouped = [dict(row) for row in rows]
    if parent_id is not None:
        grouped = [row for row in grouped if row.get("parent_id") == parent_id]
    return _tree_order(grouped)


@group_router.get("/{group_id}")
async def get_group(
    group_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    scope = await _group_scope(current_user)
    if scope.has_global:
        row = await asset_repo.get_asset_group(group_id)
        if row is None:
            raise NotFoundException("asset_group", group_id)
        payload = dict(row)
        payload["inherited"] = False
        return payload

    rows = await asset_repo.list_visible_groups(current_user["user_id"], ["group_view", "asset_manage"])
    for row in rows:
        if int(row["id"]) == group_id:
            return dict(row)
    raise NotFoundException("asset_group", group_id)


@group_router.patch("/{group_id}")
async def update_group(
    request: Request,
    group_id: int,
    body: AssetGroupUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "group_manage")
    kwargs: dict[str, Any] = {}
    for field in ("name", "description", "parent_id"):
        if field in body.model_fields_set:
            kwargs[field] = getattr(body, field)
    row = await asset_service.update_asset_group(
        group_id,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
        **kwargs,
    )
    return dict(row)


@group_router.delete("/{group_id}", status_code=204)
async def delete_group(
    request: Request,
    group_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> None:
    from ...repositories import assets as asset_repo

    group = await asset_repo.get_asset_group(group_id)
    if group is None:
        raise NotFoundException("asset_group", group_id)
    await assert_permission(current_user["user_id"], "group_manage")
    await asset_service.soft_delete_asset_group(
        group_id,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
    )


# ===================================================================
# Assets
# ===================================================================


@router.post("")
async def create_asset(
    request: Request,
    body: AssetCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    scope = await _asset_write_scope(current_user)
    if not scope.has_global and (body.group_id is None or not scope.allows(body.group_id)):
        raise PermissionDeniedException("没有在该资产组中创建资产的权限")
    return dict(
        await asset_service.create_asset(
            name=body.name,
            port=body.port,
            ci_type=body.ci_type,
            protocol_pref=body.protocol_pref,
            allow_telnet=body.allow_telnet,
            ip=body.ip,
            hostname=body.hostname,
            vendor=body.vendor,
            model=body.model,
            group_id=body.group_id,
            credential_id=body.credential_id,
            tags=body.tags,
            user_id=current_user["user_id"],
            trace_id=deps.get_trace_id(request),
        )
    )


@router.get("")
async def list_assets(
    group_id: int | None = None,
    ci_type: str | None = None,
    status: str | None = None,
    search: str | None = None,
    tag: str | None = None,
    limit: int = 100,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    scope = await _asset_read_scope(current_user)
    visible_ids: list[int] | None = None
    if not scope.has_global:
        if not scope.group_ids:
            return []
        if group_id is not None and group_id not in scope.group_ids:
            return []
        visible_ids = sorted(scope.group_ids)

    rows = await asset_repo.list_assets(
        group_id=group_id,
        ci_type=ci_type,
        status=status,
        search=search,
        tag=tag,
        limit=limit,
        offset=offset,
        visible_group_ids=visible_ids,
    )
    return [dict(row) for row in rows]


@router.get("/{asset_id}")
async def get_asset(
    asset_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    scope = await _asset_read_scope(current_user)
    row = await asset_repo.get_asset(asset_id)
    if row is None or not scope.allows(row.get("group_id")):
        raise NotFoundException("asset", asset_id)
    return dict(row)


@router.patch("/{asset_id}")
async def update_asset(
    request: Request,
    asset_id: int,
    body: AssetUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    current = await asset_repo.get_asset(asset_id)
    scope = await _asset_write_scope(current_user)
    if current is None or not scope.allows(current.get("group_id")):
        raise NotFoundException("asset", asset_id)

    kwargs = body.model_dump(exclude_unset=True)
    if "group_id" in kwargs and not scope.has_global:
        target = kwargs["group_id"]
        if target is None or not scope.allows(target):
            raise PermissionDeniedException("没有将资产移动到该资产组的权限")

    row = await asset_service.update_asset(
        asset_id,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
        **kwargs,
    )
    return dict(row)


@router.delete("/{asset_id}", status_code=204)
async def delete_asset(
    request: Request,
    asset_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> None:
    from ...repositories import assets as asset_repo
    from ...repositories import users as users_repo

    current = await asset_repo.get_asset(asset_id)
    scope = await _asset_write_scope(current_user)
    if current is None or not scope.allows(current.get("group_id")):
        raise NotFoundException("asset", asset_id)
    # 删除是破坏性操作：即使具备资产域管理权限，也只允许创建者或超管删除
    creator = current.get("created_by_id")
    if (
        creator is not None
        and int(creator) != int(current_user["user_id"])
        and not await users_repo.has_role(current_user["user_id"], "super_admin")
    ):
        raise PermissionDeniedException("只有资产创建者或超级管理员可以删除该资产")
    await asset_service.soft_delete_asset(
        asset_id,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
    )


# ===================================================================
# Asset Relations
# ===================================================================


@router.post("/relations")
async def create_relation(
    request: Request,
    body: AssetRelationCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    scope = await _asset_write_scope(current_user)
    for asset_id in (body.from_asset_id, body.to_asset_id):
        asset = await asset_repo.get_asset(asset_id)
        if asset is None or not scope.allows(asset.get("group_id")):
            raise NotFoundException("asset", asset_id)

    row = await asset_service.create_asset_relation(
        from_id=body.from_asset_id,
        to_id=body.to_asset_id,
        relation_type=body.relation_type,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
    )
    return dict(row)


@router.get("/relations/{asset_id}")
async def list_relations(
    asset_id: int,
    direction: str = "both",
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    scope = await _asset_read_scope(current_user)
    asset = await asset_repo.get_asset(asset_id)
    if asset is None or not scope.allows(asset.get("group_id")):
        raise NotFoundException("asset", asset_id)
    return [dict(row) for row in await asset_repo.list_asset_relations(asset_id, direction)]


@router.delete("/relations/{relation_id}", status_code=204)
async def delete_relation(
    request: Request,
    relation_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Response:
    from ...repositories import assets as asset_repo

    scope = await _asset_write_scope(current_user)
    relation = await asset_repo.get_asset_relation(relation_id)
    if relation is None:
        raise NotFoundException("asset_relation", relation_id)
    for asset_id in (relation["from_asset_id"], relation["to_asset_id"]):
        asset = await asset_repo.get_asset(int(asset_id))
        if asset is None or not scope.allows(asset.get("group_id")):
            raise NotFoundException("asset_relation", relation_id)
    await asset_service.delete_asset_relation(
        relation_id,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
    )
    return Response(status_code=204)


# ===================================================================
# Asset Versions (变更历史)
# ===================================================================


@router.get("/{asset_id}/versions")
async def list_versions(
    asset_id: int,
    limit: int = 50,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import assets as asset_repo

    scope = await _asset_read_scope(current_user)
    asset = await asset_repo.get_asset(asset_id)
    if asset is None or not scope.allows(asset.get("group_id")):
        raise NotFoundException("asset", asset_id)
    rows = await asset_repo.list_asset_versions(asset_id, limit=limit, offset=offset)
    return [dict(row) for row in rows]
