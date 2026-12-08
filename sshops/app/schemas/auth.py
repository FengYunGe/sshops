"""身份认证相关 Pydantic 校验模型。"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - Pydantic 需在运行时解析响应模型中的 datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from .base import RecordModel

# 常见弱口令（小写比对）；不以外部字典为依赖，覆盖报告中的典型样例
_WEAK_PASSWORDS = {
    "password",
    "password1",
    "password123",
    "passw0rd",
    "p@ssw0rd",
    "p@ssword",
    "pa$$word",
    "12345678",
    "123456789",
    "1234567890",
    "qwerty123",
    "qwertyuiop",
    "abc12345",
    "abcdefgh",
    "admin123",
    "admin@123",
    "root1234",
    "letmein",
    "welcome1",
    "iloveyou",
    "monkey123",
    "dragon123",
    "sunshine1",
    "princess1",
    "football",
    "baseball",
    "shadow123",
    "superman",
    "trustno1",
    "changeme",
    "qazwsx123",
    "1q2w3e4r",
    "zaq12wsx",
}


def validate_password_strength(value: str) -> str:
    """至少 8 位，且包含小写/大写/数字/符号中的至少三类；拒绝常见弱口令。"""
    if value.lower() in _WEAK_PASSWORDS:
        raise ValueError("Password is too common, choose a stronger one")
    classes = sum(
        [
            any(c.islower() for c in value),
            any(c.isupper() for c in value),
            any(c.isdigit() for c in value),
            any(not c.isalnum() for c in value),
        ]
    )
    if classes < 3:
        raise ValueError("Password must contain at least 3 of: lowercase, uppercase, digits, symbols")
    return value


# ===================================================================
# 角色（必须先于 UserResponse 定义，否则 Pydantic 前向引用无法解析）
# ===================================================================


class RoleResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str | None = None
    is_system: bool = False


# ===================================================================
# 用户
# ===================================================================


class UserResponse(RecordModel):
    """对外返回的用户信息（不含密码哈希）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: str | None = None
    full_name: str | None = None
    is_active: bool = True
    last_login_at: datetime | None = None
    created_at: datetime
    roles: list[RoleResponse] = Field(default_factory=list)


class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    email: EmailStr | None = None
    full_name: str | None = None
    password: str = Field(min_length=8, max_length=256)

    @field_validator("password")
    @classmethod
    def _strong_password(cls, value: str) -> str:
        return validate_password_strength(value)

    @model_validator(mode="after")
    def _password_not_username(self) -> UserCreate:
        if len(self.username) >= 3 and self.username.lower() in self.password.lower():
            raise ValueError("Password must not contain the username")
        return self


class UserUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr | None = None
    full_name: str | None = Field(default=None, max_length=128)
    is_active: bool | None = None
    # 管理员重置用户密码。留空表示不修改。
    password: str | None = Field(default=None, min_length=8, max_length=256)

    @field_validator("password")
    @classmethod
    def _strong_password(cls, value: str | None) -> str | None:
        return validate_password_strength(value) if value is not None else value


class PasswordChange(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=256)

    @field_validator("new_password")
    @classmethod
    def _strong_password(cls, value: str) -> str:
        return validate_password_strength(value)


class LogoutRequest(BaseModel):
    """登出请求体。Refresh Token 通过 POST Body 传递，避免进入 URL/日志。"""

    refresh_token: str | None = None


# ===================================================================
# 角色输入模型
# ===================================================================


class RoleCreate(BaseModel):
    name: str = Field(min_length=2, max_length=64)
    description: str | None = None


class RoleUpdate(BaseModel):
    description: str | None = None


# ===================================================================
# 权限
# ===================================================================

OperationType = Literal[
    "terminal",
    "bulk_command",
    "bulk_script",
    "script_manage",
    "schedule_manage",
    "asset_manage",
    "credential_manage",
    "audit_view",
    "user_manage",
    "read_only_command",
    "config_change",
    # 读权限（第八轮整改：读侧对象级授权）
    "asset_view",
    "group_view",
    "script_view",
    "rule_view",
    "schedule_view",
    "job_view",
    "group_manage",
]


class PermissionAssignment(BaseModel):
    role_id: int
    asset_group_id: int | None = None  # NULL = 全部资产组
    operation_type: OperationType


class PermissionCheck(BaseModel):
    operation_type: OperationType
    asset_group_id: int | None = None


# ===================================================================
# 认证
# ===================================================================


class LoginRequest(BaseModel):
    username: str
    password: str


class TokenResponse(BaseModel):
    """登录/刷新后的令牌响应。"""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    access_expires_in: int
    refresh_expires_in: int
    user: UserResponse


class RefreshRequest(BaseModel):
    """刷新请求。

    Bearer 客户端必须传 refresh_token；Cookie 客户端允许空对象，
    服务端从 HttpOnly Cookie 读取并校验 CSRF。
    """

    refresh_token: str | None = None


class TokenInfo(BaseModel):
    """当前访问令牌解析后的信息（无数据库查询）。"""

    user_id: int
    username: str
    exp: datetime
    scopes: list[OperationType] = []
