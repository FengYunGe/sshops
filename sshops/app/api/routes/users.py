"""用户与角色管理 API —— 仅 user_manage 权限可访问。

安全约束：
- 绝不返回 password_hash
- 系统角色不可删除
- 不能删除最后一个超管
- 所有变更写审计
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request

from ...exceptions import ConflictException, InvalidArgumentException, NotFoundException
from ...repositories import audit_logs as audit_repo
from ...repositories import users as user_repo
from ...schemas.auth import (
    PermissionAssignment,
    RoleCreate,
    RoleResponse,
    RoleUpdate,
    UserCreate,
    UserResponse,
    UserUpdate,
)
from ...services import auth as auth_service
from .. import deps

logger = logging.getLogger("sshops.api.users")

router = APIRouter(prefix="/api", tags=["users"])


def _user_payload(row: Any, roles: list[Any]) -> dict[str, Any]:
    """构造安全的用户响应（剔除 password_hash）。"""
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "email": row.get("email"),
        "full_name": row.get("full_name"),
        "is_active": bool(row["is_active"]),
        "last_login_at": row.get("last_login_at"),
        "created_at": row["created_at"],
        "roles": [
            {
                "id": int(r["id"]),
                "name": r["name"],
                "description": r.get("description"),
                "is_system": bool(r.get("is_system", False)),
            }
            for r in roles
        ],
    }


async def _audit(
    request: Request, user_id: int, action: str, obj_id: Any, detail: dict[str, Any] | None = None
) -> None:
    await audit_repo.log_event(
        action=action,
        object_type="user" if action.startswith("user") else "role",
        object_id=str(obj_id),
        result="success",
        user_id=user_id,
        trace_id=deps.get_trace_id(request),
        detail=detail or {},
    )


# ===================================================================
# Users
# ===================================================================


@router.get("/users")
async def list_users(
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
    _: None = Depends(deps.require_admin()),
) -> Any:
    rows = await user_repo.list_users(limit=limit, offset=offset, search=search)
    out = []
    for row in rows:
        roles = await user_repo.get_user_roles(int(row["id"]))
        out.append(_user_payload(row, roles))
    return out


@router.post("/users", response_model=UserResponse)
async def create_user(
    request: Request,
    body: UserCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> Any:
    existing = await user_repo.get_user_by_username(body.username)
    if existing is not None:
        raise ConflictException(f"用户名 {body.username} 已存在")

    row = await user_repo.create_user(
        username=body.username,
        password_hash=auth_service.hash_password(body.password),
        email=str(body.email) if body.email else None,
        full_name=body.full_name,
    )
    await _audit(request, current_user["user_id"], "user.create", row["id"], {"username": body.username})
    return _user_payload(row, [])


@router.get("/users/{user_id}", response_model=UserResponse)
async def get_user(
    user_id: int,
    _: None = Depends(deps.require_admin()),
) -> Any:
    row = await user_repo.get_user_by_id(user_id)
    if row is None:
        raise NotFoundException("user", user_id)
    roles = await user_repo.get_user_roles(user_id)
    return _user_payload(row, roles)


@router.patch("/users/{user_id}", response_model=UserResponse)
async def update_user(
    request: Request,
    user_id: int,
    body: UserUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> Any:
    row = await user_repo.get_user_by_id(user_id)
    if row is None:
        raise NotFoundException("user", user_id)

    fields = body.model_dump(exclude_unset=True)
    if "email" in fields and fields["email"] is not None:
        fields["email"] = str(fields["email"])
    if fields.get("is_active") is False and await user_repo.is_last_admin(user_id):
        raise InvalidArgumentException("不能停用最后一个超级管理员")

    # 管理员重置密码：hash 后写入 password_hash，自增 token_version 使旧 access token
    # 立即失效，并吊销该用户全部 refresh token，迫使旧会话重新登录。
    if "password" in fields and fields["password"]:
        fields["password_hash"] = auth_service.hash_password(fields["password"])
        del fields["password"]
        fields["token_version"] = int(row["token_version"]) + 1
        from ...repositories import refresh_tokens as rt_repo

        await rt_repo.revoke_all_for_user(user_id)

    updated = await user_repo.update_user(user_id, **fields) if fields else row
    await _audit(request, current_user["user_id"], "user.update", user_id, {"fields": list(fields)})
    return _user_payload(updated or row, await user_repo.get_user_roles(user_id))


@router.delete("/users/{user_id}", status_code=204)
async def delete_user(
    request: Request,
    user_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> None:
    row = await user_repo.get_user_by_id(user_id)
    if row is None:
        raise NotFoundException("user", user_id)
    if user_id == current_user["user_id"]:
        raise InvalidArgumentException("不能删除当前登录的账号")
    if await user_repo.is_last_admin(user_id):
        raise InvalidArgumentException("不能删除最后一个超级管理员")

    await user_repo.soft_delete_user(user_id)
    await _audit(request, current_user["user_id"], "user.delete", user_id, {"username": row["username"]})


@router.post("/users/{user_id}/roles", response_model=UserResponse)
async def assign_role(
    request: Request,
    user_id: int,
    body: dict[str, int],
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> Any:
    role_id = int(body.get("role_id", 0))
    if role_id <= 0:
        raise InvalidArgumentException("必须提供 role_id")
    role = await user_repo.get_role_by_id(role_id)
    if role is None:
        raise NotFoundException("role", role_id)
    if await user_repo.get_user_by_id(user_id) is None:
        raise NotFoundException("user", user_id)

    await user_repo.assign_role_to_user(user_id, role_id)
    await _audit(request, current_user["user_id"], "user.assign_role", user_id, {"role": role["name"]})
    row = await user_repo.get_user_by_id(user_id)
    return _user_payload(row, await user_repo.get_user_roles(user_id))


@router.delete("/users/{user_id}/roles/{role_id}", status_code=204)
async def remove_role(
    request: Request,
    user_id: int,
    role_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> None:
    if await user_repo.get_user_by_id(user_id) is None:
        raise NotFoundException("user", user_id)
    await user_repo.remove_role_from_user(user_id, role_id)
    await _audit(request, current_user["user_id"], "user.remove_role", user_id, {"role_id": role_id})


# ===================================================================
# Roles
# ===================================================================


@router.get("/roles", response_model=list[RoleResponse])
async def list_roles(
    _: None = Depends(deps.require_admin()),
) -> Any:
    # asyncpg.Record 是序列类型，直接作为 list 响应会被 Pydantic 按位置解析，需转 dict
    return [dict(row) for row in await user_repo.list_roles()]


@router.post("/roles", response_model=RoleResponse)
async def create_role(
    request: Request,
    body: RoleCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> Any:
    if await user_repo.get_role_by_name(body.name) is not None:
        raise ConflictException(f"角色名 {body.name} 已存在")
    row = await user_repo.create_role(body.name, body.description)
    await _audit(request, current_user["user_id"], "role.create", row["id"], {"name": body.name})
    return dict(row)


@router.patch("/roles/{role_id}", response_model=RoleResponse)
async def update_role(
    request: Request,
    role_id: int,
    body: RoleUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> Any:
    if await user_repo.get_role_by_id(role_id) is None:
        raise NotFoundException("role", role_id)
    fields = body.model_dump(exclude_unset=True)
    row = await user_repo.update_role(role_id, **fields) if fields else await user_repo.get_role_by_id(role_id)
    await _audit(request, current_user["user_id"], "role.update", role_id)
    return dict(row) if row is not None else None


@router.delete("/roles/{role_id}", status_code=204)
async def delete_role(
    request: Request,
    role_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> None:
    role = await user_repo.get_role_by_id(role_id)
    if role is None:
        raise NotFoundException("role", role_id)
    if role["is_system"]:
        raise InvalidArgumentException("系统内置角色不能删除")
    if await user_repo.count_users_with_role(role_id) > 0:
        raise InvalidArgumentException("角色仍分配给用户，请先解除绑定")
    await user_repo.soft_delete_role(role_id)
    await _audit(request, current_user["user_id"], "role.delete", role_id, {"name": role["name"]})


@router.get("/roles/{role_id}/permissions")
async def list_role_permissions(
    role_id: int,
    _: None = Depends(deps.require_admin()),
) -> Any:
    if await user_repo.get_role_by_id(role_id) is None:
        raise NotFoundException("role", role_id)
    rows = await user_repo.list_role_permissions(role_id)
    return [dict(r) for r in rows]


@router.post("/roles/{role_id}/permissions")
async def grant_permission(
    request: Request,
    role_id: int,
    body: PermissionAssignment,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> Any:
    if body.role_id != role_id:
        raise InvalidArgumentException("路径中的 role_id 与请求体不一致")
    if await user_repo.get_role_by_id(role_id) is None:
        raise NotFoundException("role", role_id)
    await user_repo.grant_permission(role_id, body.operation_type, body.asset_group_id)
    await _audit(
        request,
        current_user["user_id"],
        "role.grant_permission",
        role_id,
        {"operation": body.operation_type, "asset_group_id": body.asset_group_id},
    )
    return {"ok": True}


@router.delete("/roles/{role_id}/permissions", status_code=204)
async def revoke_permission(
    request: Request,
    role_id: int,
    operation_type: str,
    asset_group_id: int | None = None,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
    _: None = Depends(deps.require_admin()),
) -> None:
    if await user_repo.get_role_by_id(role_id) is None:
        raise NotFoundException("role", role_id)
    await user_repo.revoke_permission(role_id, operation_type, asset_group_id)
    await _audit(
        request,
        current_user["user_id"],
        "role.revoke_permission",
        role_id,
        {"operation": operation_type, "asset_group_id": asset_group_id},
    )
