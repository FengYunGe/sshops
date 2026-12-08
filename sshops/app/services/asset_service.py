"""Asset Service —— CMDB 业务逻辑 + 事务边界 + 变更历史。

职责：
- 资产/资产组 CRUD（服务端业务校验）
- 递归 CTE 防循环（资产关系新边创建前检查）
- 变更记录自动写入 asset_versions（事务内快照）
- 权限校验（asset_manage 操作权限 + 资产组范围）
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..db.pool import get_pool
from ..exceptions import InvalidArgumentException, NotFoundException
from ..repositories import assets as asset_repo
from ..repositories import audit_logs as audit_repo

logger = logging.getLogger("sshops.services.assets")

# 用于 PATCH 语义：区分“未提交该字段”与“显式传 null”
_UNSET: Any = object()


# ---------------------------------------------------------------------------
# 快照 + diff
# ---------------------------------------------------------------------------


def _row_to_dict(row: Any) -> dict[str, Any]:
    """asyncpg.Record → dict，排除敏感字段和时间戳。"""
    if row is None:
        return {}
    d: dict[str, Any] = dict(row)
    # 审计/时间戳字段不进入变更快照（已在 created_at/updated_at 跟踪）
    for k in ("created_at", "updated_at", "deleted_at"):
        d.pop(k, None)
    return d


def _compute_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """计算 before→after 字段变更，返回 {field: {"before": ..., "after": ...}}。"""
    diff: dict[str, dict[str, Any]] = {}
    all_keys = set(before.keys()) | set(after.keys())
    for key in all_keys:
        b = before.get(key)
        a = after.get(key)
        # JSON 类型要做规范化比较
        if isinstance(b, (list, dict)) or isinstance(a, (list, dict)):
            b_norm = json.dumps(b, sort_keys=True, default=str) if b is not None else None
            a_norm = json.dumps(a, sort_keys=True, default=str) if a is not None else None
        else:
            b_norm = b
            a_norm = a
        if b_norm != a_norm:
            diff[key] = {"before": b, "after": a}
    return diff


# ---------------------------------------------------------------------------
# Asset Groups
# ---------------------------------------------------------------------------


MAX_GROUP_DEPTH = 3


async def create_asset_group(
    *,
    name: str,
    parent_id: int | None = None,
    description: str | None = None,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> Any:
    """创建资产组。校验父组存在且嵌套深度不超过 MAX_GROUP_DEPTH。"""
    if parent_id is not None:
        parent = await asset_repo.get_asset_group(parent_id)
        if parent is None:
            raise NotFoundException("asset_group", parent_id)
        parent_depth = await asset_repo.get_group_depth(parent_id)
        if parent_depth + 1 > MAX_GROUP_DEPTH:
            raise InvalidArgumentException(f"资产组嵌套层级不能超过 {MAX_GROUP_DEPTH} 层")

    row = await asset_repo.create_asset_group(name=name, parent_id=parent_id, description=description)

    await audit_repo.log_event(
        action="asset_group.create",
        object_type="asset_group",
        object_id=str(row["id"]),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={"name": name, "parent_id": parent_id},
    )
    return row


async def update_asset_group(
    asset_group_id: int,
    *,
    name: Any = _UNSET,
    description: Any = _UNSET,
    parent_id: Any = _UNSET,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> Any:
    """更新资产组名称/描述/父组。移动时校验目标存在且不能形成环。"""
    group = await asset_repo.get_asset_group(asset_group_id)
    if group is None:
        raise NotFoundException("asset_group", asset_group_id)

    fields: dict[str, Any] = {}
    if name is not _UNSET:
        fields["name"] = name
    if description is not _UNSET:
        fields["description"] = description
    if parent_id is not _UNSET:
        if parent_id is not None:
            if int(parent_id) == asset_group_id:
                raise InvalidArgumentException("不能把资产组移动到自身下面")
            parent = await asset_repo.get_asset_group(int(parent_id))
            if parent is None:
                raise NotFoundException("asset_group", parent_id)
            subtree = await asset_repo.expand_group_ids([asset_group_id])
            if int(parent_id) in subtree:
                raise InvalidArgumentException("不能把资产组移动到自己的子组下面")
            depth = await asset_repo.get_group_depth(int(parent_id))
            if depth + 1 > MAX_GROUP_DEPTH:
                raise InvalidArgumentException(f"资产组嵌套层级不能超过 {MAX_GROUP_DEPTH} 层")
        fields["parent_id"] = parent_id

    if not fields:
        return group

    row = await asset_repo.update_asset_group(asset_group_id, **fields)
    await audit_repo.log_event(
        action="asset_group.update",
        object_type="asset_group",
        object_id=str(asset_group_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={"fields": sorted(fields)},
    )
    return row


async def soft_delete_asset_group(
    asset_group_id: int,
    *,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> bool:
    """删除资产组。如果有子组或资产，拒绝删除。"""
    group = await asset_repo.get_asset_group(asset_group_id)
    if group is None:
        raise NotFoundException("asset_group", asset_group_id)

    children = await asset_repo.list_child_groups(asset_group_id)
    if children:
        raise InvalidArgumentException(f"资产组下还有 {len(children)} 个子组，请先删除或移动子组")

    assets = await asset_repo.count_assets_in_group(asset_group_id)
    if assets > 0:
        raise InvalidArgumentException(f"资产组下还有 {assets} 台资产，请先移动或删除资产")

    ok = await asset_repo.soft_delete_asset_group(asset_group_id)
    if ok:
        await audit_repo.log_event(
            action="asset_group.delete",
            object_type="asset_group",
            object_id=str(asset_group_id),
            result="success",
            user_id=user_id,
            trace_id=trace_id,
        )
    return ok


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
    user_id: int | None = None,
    trace_id: str | None = None,
) -> Any:
    """创建资产。事务内做：创建 → 写变更记录 → 审计。"""
    pool = get_pool()

    # 前置校验：资产组/凭证存在性（如果提供）
    if group_id is not None:
        grp = await asset_repo.get_asset_group(group_id)
        if grp is None:
            raise NotFoundException("asset_group", group_id)

    from ..repositories import credentials as cred_repo

    if credential_id is not None:
        cred = await cred_repo.get_credential(credential_id)
        if cred is None:
            raise NotFoundException("credential", credential_id)

    async with pool.acquire() as conn, conn.transaction():
        asset = await asset_repo.create_asset(
            name=name,
            port=port,
            ci_type=ci_type,
            protocol_pref=protocol_pref,
            allow_telnet=allow_telnet,
            ip=ip,
            hostname=hostname,
            vendor=vendor,
            model=model,
            group_id=group_id,
            credential_id=credential_id,
            tags=tags,
            created_by_id=user_id,
            connection=conn,
        )

        # 写变更记录（创建时 before_snapshot 为空，记录初始状态）
        before: dict[str, Any] = {}
        after = _row_to_dict(asset)
        await asset_repo.record_asset_version(
            asset_id=asset["id"],
            before_snapshot=before,
            after_snapshot=after,
            diff=_compute_diff(before, after),
            changed_by_id=user_id,
            change_reason="asset_created",
            connection=conn,
        )

    await audit_repo.log_event(
        action="asset.create",
        object_type="asset",
        object_id=str(asset["id"]),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={"name": name, "ci_type": ci_type, "group_id": group_id},
    )
    return asset


async def update_asset(
    asset_id: int,
    *,
    name: str | None = None,
    port: int | None = None,
    ci_type: str | None = None,
    protocol_pref: str | None = None,
    allow_telnet: bool | None = None,
    ip: Any = _UNSET,
    hostname: Any = _UNSET,
    vendor: Any = _UNSET,
    model: Any = _UNSET,
    group_id: Any = _UNSET,  # 显式 None 表示从组移除
    credential_id: Any = _UNSET,  # 显式 None 表示解绑凭证
    tags: Any = _UNSET,
    user_id: int | None = None,
    trace_id: str | None = None,
    change_reason: str | None = None,
) -> Any:
    """更新资产。事务内：读快照 → 更新 → 写变更记录。"""
    pool = get_pool()
    existing = await asset_repo.get_asset(asset_id)
    if existing is None:
        raise NotFoundException("asset", asset_id)

    # 收集要更新的字段
    fields: dict[str, Any] = {}
    if name is not None:
        fields["name"] = name
    if port is not None:
        fields["port"] = port
    if ci_type is not None:
        fields["ci_type"] = ci_type
    if protocol_pref is not None:
        fields["protocol_pref"] = protocol_pref
    if allow_telnet is not None:
        fields["allow_telnet"] = allow_telnet
    if ip is not _UNSET:
        fields["ip"] = ip
    if hostname is not _UNSET:
        fields["hostname"] = hostname
    if vendor is not _UNSET:
        fields["vendor"] = vendor
    if model is not _UNSET:
        fields["model"] = model
    if group_id is not _UNSET:
        fields["group_id"] = group_id
    if credential_id is not _UNSET:
        fields["credential_id"] = credential_id
    if tags is not _UNSET:
        fields["tags"] = tags or []

    if not fields:
        return existing

    # 地址完整性：更新后仍必须至少保留 IP 或主机名
    new_ip = fields["ip"] if "ip" in fields else existing.get("ip")
    new_hostname = fields["hostname"] if "hostname" in fields else existing.get("hostname")
    if not (new_ip or new_hostname):
        raise InvalidArgumentException("资产必须至少保留 IP 或主机名")

    # 如果变更了 group_id，检查新资产组存在性（None = 移出分组）
    if "group_id" in fields and fields["group_id"] is not None:
        grp = await asset_repo.get_asset_group(fields["group_id"])
        if grp is None:
            raise NotFoundException("asset_group", fields["group_id"])

    # 如果变更了 credential_id，检查新凭证存在性（None = 解绑）
    if "credential_id" in fields and fields["credential_id"] is not None:
        from ..repositories import credentials as cred_repo

        cred = await cred_repo.get_credential(fields["credential_id"])
        if cred is None:
            raise NotFoundException("credential", fields["credential_id"])

    async with pool.acquire() as conn, conn.transaction():
        before = _row_to_dict(existing)
        updated = await asset_repo.update_asset(asset_id, **fields)
        after = _row_to_dict(updated)

        diff = _compute_diff(before, after)
        if diff:
            await asset_repo.record_asset_version(
                asset_id=asset_id,
                before_snapshot=before,
                after_snapshot=after,
                diff=diff,
                changed_by_id=user_id,
                change_reason=change_reason,
                connection=conn,
            )

    await audit_repo.log_event(
        action="asset.update",
        object_type="asset",
        object_id=str(asset_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={"changed_fields": list(fields.keys())},
    )
    return updated


async def soft_delete_asset(
    asset_id: int,
    *,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> bool:
    asset = await asset_repo.get_asset(asset_id)
    if asset is None:
        raise NotFoundException("asset", asset_id)

    ok = await asset_repo.soft_delete_asset(asset_id)
    if ok:
        await audit_repo.log_event(
            action="asset.delete",
            object_type="asset",
            object_id=str(asset_id),
            result="success",
            user_id=user_id,
            trace_id=trace_id,
        )
    return ok


# ---------------------------------------------------------------------------
# Asset Relations
# ---------------------------------------------------------------------------


async def delete_asset_relation(
    relation_id: int,
    *,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> None:
    """删除资产关系（幂等外的显式删除需要审计）。"""
    relation = await asset_repo.get_asset_relation(relation_id)
    if relation is None:
        raise NotFoundException("asset_relation", relation_id)
    await asset_repo.delete_asset_relation(relation_id)
    await audit_repo.log_event(
        action="asset_relation.delete",
        object_type="asset_relation",
        object_id=str(relation_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={
            "from_asset_id": int(relation["from_asset_id"]),
            "to_asset_id": int(relation["to_asset_id"]),
            "relation_type": relation["relation_type"],
        },
    )


async def create_asset_relation(
    from_id: int,
    to_id: int,
    relation_type: str,
    *,
    user_id: int | None = None,
    trace_id: str | None = None,
) -> Any:
    """创建资产关系。事务内做：校验双方存在 → 防循环 CTE 检查 → 创建。"""
    if from_id == to_id:
        raise InvalidArgumentException("不能创建指向自身的关系")

    from_asset = await asset_repo.get_asset(from_id)
    if from_asset is None:
        raise NotFoundException("asset", from_id)
    to_asset = await asset_repo.get_asset(to_id)
    if to_asset is None:
        raise NotFoundException("asset", to_id)

    # 防循环：检查是否已有环
    if await asset_repo.is_cyclic_new_relation(from_id, to_id):
        raise InvalidArgumentException("该关系会形成循环依赖，已拒绝")

    # 幂等：已存在则返回现有记录
    if await asset_repo.has_relation(from_id, to_id, relation_type):
        relations = await asset_repo.list_asset_relations(from_id, "out")
        for r in relations:
            if r["to_asset_id"] == to_id and r["relation_type"] == relation_type:
                return r

    row = await asset_repo.create_asset_relation(from_id, to_id, relation_type)

    await audit_repo.log_event(
        action="asset_relation.create",
        object_type="asset_relation",
        object_id=str(row["id"]),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail={"from": from_id, "to": to_id, "type": relation_type},
    )
    return row
