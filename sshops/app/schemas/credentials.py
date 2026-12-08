"""凭证相关 Pydantic 校验模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .base import RecordModel

CredentialType = Literal["ssh_password", "ssh_private_key"]


# ===================================================================
# 返回模型（绝不明文密码/私钥）
# ===================================================================


class CredentialResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    type: CredentialType
    username: str
    description: str | None = None
    created_at: Any
    updated_at: Any
    # 注意：绝不返回加密数据或 nonce


# ===================================================================
# 创建请求
# ===================================================================


class CredentialCreateBase(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    username: str = Field(min_length=1, max_length=256)
    description: str | None = None


class SSHPasswordCredentialCreate(CredentialCreateBase):
    type: Literal["ssh_password"] = "ssh_password"
    password: str = Field(min_length=1, max_length=4096)


class SSHPrivateKeyCredentialCreate(CredentialCreateBase):
    type: Literal["ssh_private_key"] = "ssh_private_key"
    private_key: str = Field(min_length=1, max_length=65536)
    passphrase: str | None = None


CredentialCreate = SSHPasswordCredentialCreate | SSHPrivateKeyCredentialCreate


# ===================================================================
# 更新请求
# ===================================================================


class CredentialUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    username: str | None = None
    description: str | None = None
    password: str | None = None  # 提供则重新加密替换
    private_key: str | None = None  # 提供则重新加密替换
    passphrase: str | None = None  # 提供则重新加密替换


class CredentialTest(BaseModel):
    """快速验证凭证能否 SSH 连接目标（测试接口用）。"""

    asset_id: int


class CredentialUse(BaseModel):
    """Connector 层使用时的内部数据（Service 层输出，不暴露 API）。"""

    credential_id: int
    credential_type: CredentialType
    username: str
    password: str | None = None
    private_key: str | None = None
    passphrase: str | None = None
