"""Script Library API 路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from ...exceptions import NotFoundException, PermissionDeniedException
from ...repositories import audit_logs as audit_repo
from ...repositories import scripts as script_repo
from ...repositories import users as user_repo
from ...schemas.scripts import (
    ScriptCreate,
    ScriptResponse,
    ScriptUpdate,
    ScriptVersionCreate,
    ScriptVersionResponse,
)
from ...services.auth import assert_any_permission, assert_permission
from ...services.redaction import mask_command_secrets
from .. import deps

logger = __import__("logging").getLogger("sshops.api.scripts")

router = APIRouter(prefix="/api/scripts", tags=["scripts"])


async def _authorize_script_write(
    request: Request,
    current_user: dict[str, Any],
    script_id: int | None = None,
) -> Any:
    """脚本写操作统一鉴权：权限拆分 + 对象级所有权校验。

    - 写操作要求独立 `script_manage` 权限，`bulk_script` 仅用于执行脚本；
    - 非超级管理员只能修改/删除自己创建的脚本，防止水平越权；
    - 目标脚本不存在时统一返回 404，避免静默成功。
    """
    await assert_permission(current_user["user_id"], "script_manage")
    if script_id is None:
        return None

    row = await script_repo.get_script(script_id)
    if row is None:
        raise NotFoundException("script", script_id)

    if not await user_repo.has_role(current_user["user_id"], "super_admin") and int(row["created_by_id"] or 0) != int(
        current_user["user_id"]
    ):
        raise PermissionDeniedException("不能修改其他用户创建的脚本")
    return row


async def _audit_script(
    request: Request,
    current_user: dict[str, Any],
    action: str,
    script_id: int,
    detail: dict[str, Any] | None = None,
) -> None:
    await audit_repo.log_event(
        action=action,
        object_type="script",
        object_id=str(script_id),
        result="success",
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
        detail=detail or {},
    )


@router.get("")
async def list_scripts(
    enabled_only: bool = False,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_any_permission(current_user["user_id"], "script_view", "script_manage", "bulk_script")
    rows = await script_repo.list_scripts(
        enabled_only=enabled_only,
        search=search,
        limit=limit,
        offset=offset,
    )
    return [dict(row) for row in rows]


@router.post("", response_model=ScriptResponse)
async def create_script(
    request: Request,
    body: ScriptCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await _authorize_script_write(request, current_user)

    row = await script_repo.create_script(
        name=body.name,
        description=body.description,
        parameters=[p.model_dump() for p in body.parameters],
        content=body.content,
        change_summary=body.change_summary,
        created_by_id=current_user["user_id"],
    )
    await _audit_script(request, current_user, "script.create", int(row["id"]), {"name": body.name})
    return row


@router.get("/{script_id}", response_model=ScriptResponse)
async def get_script(
    script_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_any_permission(current_user["user_id"], "script_view", "script_manage", "bulk_script")
    row = await script_repo.get_script(script_id)
    if row is None:
        raise NotFoundException("script", script_id)
    return row


@router.patch("/{script_id}", response_model=ScriptResponse)
async def update_script(
    request: Request,
    script_id: int,
    body: ScriptUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await _authorize_script_write(request, current_user, script_id)

    kwargs = body.model_dump(exclude_unset=True)
    if "parameters" in kwargs and kwargs["parameters"] is not None:
        kwargs["parameters"] = [p.model_dump() for p in kwargs["parameters"]]
    if not kwargs:
        row = await script_repo.get_script(script_id)
        if row is None:
            raise NotFoundException("script", script_id)
        return row

    updated = await script_repo.update_script(script_id, **kwargs)
    if updated is None:
        raise NotFoundException("script", script_id)
    await _audit_script(request, current_user, "script.update", script_id, {"fields": sorted(kwargs)})
    return updated


@router.delete("/{script_id}", status_code=204)
async def delete_script(
    request: Request,
    script_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> None:
    await _authorize_script_write(request, current_user, script_id)
    if not await script_repo.soft_delete_script(script_id):
        raise NotFoundException("script", script_id)
    await _audit_script(request, current_user, "script.delete", script_id)


# --- Versions ---


@router.get("/{script_id}/versions")
async def list_versions(
    script_id: int,
    limit: int = 50,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    # 版本正文是将在受管资产上执行的代码，且常内联凭据；仅脚本管理员可读，
    # 且读取时与作业/定时任务命令使用同一套脱敏规则（DB 保留原文供执行）。
    await assert_permission(current_user["user_id"], "script_manage")
    rows = await script_repo.list_script_versions(script_id, limit=limit, offset=offset)
    out = []
    for row in rows:
        item = dict(row)
        item["content"] = mask_command_secrets(item.get("content"))
        out.append(item)
    return out


@router.post("/{script_id}/versions", response_model=ScriptVersionResponse)
async def create_version(
    request: Request,
    script_id: int,
    body: ScriptVersionCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await _authorize_script_write(request, current_user, script_id)

    version = await script_repo.create_script_version(
        script_id,
        content=body.content,
        change_summary=body.change_summary,
        created_by_id=current_user["user_id"],
    )
    await _audit_script(
        request,
        current_user,
        "script.version_create",
        script_id,
        {"version": int(version["version"]), "content_length": len(body.content)},
    )
    return version


@router.get("/{script_id}/versions/{version}", response_model=ScriptVersionResponse)
async def get_version(
    script_id: int,
    version: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "script_manage")
    row = await script_repo.get_script_version(script_id, version)
    if row is None:
        raise NotFoundException("script_version", f"{script_id}:{version}")
    payload = dict(row)
    payload["content"] = mask_command_secrets(payload.get("content"))
    return payload
