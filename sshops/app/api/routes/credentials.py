"""Credential API 路由 —— 凭证管理（不明文返回）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from ...schemas.credentials import (
    CredentialResponse,
    CredentialUpdate,
    SSHPasswordCredentialCreate,
    SSHPrivateKeyCredentialCreate,
)
from ...services import credential_management as cred_service
from ...services.auth import assert_permission
from .. import deps

logger = __import__("logging").getLogger("sshops.api.credentials")

router = APIRouter(prefix="/api/credentials", tags=["credentials"])


@router.post("", response_model=CredentialResponse)
async def create_credential(
    request: Request,
    body: SSHPasswordCredentialCreate | SSHPrivateKeyCredentialCreate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "credential_manage")

    secret = body.password if isinstance(body, SSHPasswordCredentialCreate) else body.private_key

    return await cred_service.create_credential(
        name=body.name,
        username=body.username,
        credential_type=body.type,
        secret_payload=secret,
        passphrase=body.passphrase if hasattr(body, "passphrase") else None,
        description=body.description,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
    )


@router.get("", response_model=list[CredentialResponse])
async def list_credentials(
    credential_type: str | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import credentials as cred_repo

    await assert_permission(current_user["user_id"], "credential_manage")
    rows = await cred_repo.list_credentials(
        credential_type=credential_type,
        search=search,
        limit=limit,
        offset=offset,
    )
    # 交给响应模型过滤 encrypted_data / nonce 等 BYTEA 字段，避免 JSON 序列化 500
    return rows


@router.get("/{credential_id}", response_model=CredentialResponse)
async def get_credential(
    credential_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    from ...repositories import credentials as cred_repo

    await assert_permission(current_user["user_id"], "credential_manage")
    row = await cred_repo.get_credential(credential_id)
    if row is None:
        from ...exceptions import NotFoundException

        raise NotFoundException("credential", credential_id)
    return row


@router.patch("/{credential_id}", response_model=CredentialResponse)
async def update_credential(
    request: Request,
    credential_id: int,
    body: CredentialUpdate,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await assert_permission(current_user["user_id"], "credential_manage")

    # 如果提供了密码/私钥，重新加密替换；否则只更新元数据
    kwargs = body.model_dump(exclude_unset=True)
    new_secret = kwargs.pop("password", None) or kwargs.pop("private_key", None)
    passphrase = kwargs.pop("passphrase", None)

    if new_secret is not None:
        row = await cred_service.rotate_credential_secret(
            credential_id,
            new_secret,
            passphrase=passphrase,
            user_id=current_user["user_id"],
            trace_id=deps.get_trace_id(request),
        )
        return dict(row)
    elif kwargs:
        from ...repositories import credentials as cred_repo

        row = await cred_repo.update_credential_metadata(credential_id, **kwargs)
        if row is None:
            from ...exceptions import NotFoundException

            raise NotFoundException("credential", credential_id)
        return row
    else:
        from ...repositories import credentials as cred_repo

        row = await cred_repo.get_credential(credential_id)
        if row is None:
            from ...exceptions import NotFoundException

            raise NotFoundException("credential", credential_id)
        return row


@router.delete("/{credential_id}", status_code=204)
async def delete_credential(
    request: Request,
    credential_id: int,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> None:
    await assert_permission(current_user["user_id"], "credential_manage")
    from ...repositories import credentials as cred_repo
    from ...repositories import users as users_repo

    credential = await cred_repo.get_credential(credential_id)
    if credential is None:
        from ...exceptions import NotFoundException

        raise NotFoundException("credential", credential_id)
    creator = credential.get("created_by_id")
    if (
        creator is not None
        and int(creator) != int(current_user["user_id"])
        and not await users_repo.has_role(current_user["user_id"], "super_admin")
    ):
        from ...exceptions import PermissionDeniedException

        raise PermissionDeniedException("只有凭证创建者或超级管理员可以删除该凭证")
    await cred_service.soft_delete_credential(
        credential_id,
        user_id=current_user["user_id"],
        trace_id=deps.get_trace_id(request),
    )
