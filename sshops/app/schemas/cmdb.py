"""CMDB 相关 Pydantic 校验模型。"""

from __future__ import annotations

import ipaddress
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .base import RecordModel

# 资产地址归一化：允许 RFC1918 私网（运维平台核心场景），拒绝回环/链路本地/
# 元数据/CGNAT/保留地址，以及 URL scheme、八/十/十六进制等 SSRF 常见变形。
_RESERVED_HOSTNAMES = {"localhost", "metadata", "metadata.google.internal"}
_HOSTNAME_RE = re.compile(
    r"(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
)
_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def validate_asset_address(value: str | None) -> str | None:
    """校验资产 IP/主机名，拒绝可被用于 SSRF 的特殊目标形式。"""
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        raise ValueError("地址不能为空")
    lowered = raw.lower()
    if "://" in raw or lowered.startswith(("file:", "gopher:", "dict:", "http:", "https:")):
        raise ValueError("地址不能包含 URL scheme")
    if any(ch.isspace() for ch in raw):
        raise ValueError("地址不能包含空白字符")

    candidate = raw[1:-1] if raw.startswith("[") and raw.endswith("]") else raw
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        if lowered in _RESERVED_HOSTNAMES:
            raise ValueError("该主机名是保留地址") from None
        if lowered.startswith("0x") or any(label.startswith("0x") for label in lowered.split(".")):
            raise ValueError("不允许使用十六进制形式地址") from None
        if re.fullmatch(r"[0-9.]+", candidate):
            raise ValueError("IP 地址格式不正确") from None
        if not _HOSTNAME_RE.fullmatch(candidate):
            raise ValueError("主机名格式不正确") from None
        return value

    target = getattr(address, "ipv4_mapped", None) or address
    if target.is_loopback or target.is_link_local or target.is_unspecified or target.is_multicast or target.is_reserved:
        raise ValueError("不允许使用回环、链路本地或保留地址，请填写内网可达的 IP 或主机名")
    if target.version == 4 and target in _CGNAT:
        raise ValueError("Address is not allowed (CGNAT/metadata range)")
    return value


# ===================================================================
# 资产组
# ===================================================================


class AssetGroupResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    parent_id: int | None = None
    name: str
    description: str | None = None


class AssetGroupCreate(BaseModel):
    parent_id: int | None = None
    name: str = Field(min_length=1, max_length=128)
    description: str | None = None


class AssetGroupUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    parent_id: int | None = None  # 显式传 None 表示移到根
    description: str | None = None


# ===================================================================
# 资产
# ===================================================================

# CI 类型枚举（匹配数据库 CHECK 约束）
CiType = Literal[
    "physical_server",
    "virtual_machine",
    "network_device",
    "security_device",
    "generic_ssh",
]

ProtocolPref = Literal["ssh", "telnet", "auto"]


class AssetResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    ip: str | None = None
    hostname: str | None = None
    port: int
    ci_type: CiType
    vendor: str | None = None
    model: str | None = None
    protocol_pref: ProtocolPref
    allow_telnet: bool
    group_id: int | None = None
    credential_id: int | None = None
    tags: list[str] = []
    status: str
    created_at: Any
    updated_at: Any


class AssetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    ip: str | None = None
    hostname: str | None = None
    port: int = Field(default=22, ge=1, le=65535)
    ci_type: CiType = "generic_ssh"
    vendor: str | None = None
    model: str | None = None
    protocol_pref: ProtocolPref = "ssh"
    allow_telnet: bool = False
    group_id: int | None = None
    credential_id: int | None = None
    tags: list[str] = Field(default_factory=list, max_length=64)

    @field_validator("ip", "hostname")
    @classmethod
    def _valid_address(cls, value: str | None) -> str | None:
        return validate_asset_address(value)

    @model_validator(mode="after")
    def _require_address(self) -> AssetCreate:
        if not (self.ip or self.hostname):
            raise ValueError("资产必须至少填写 IP 或主机名")
        return self


class AssetUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    ip: str | None = None
    hostname: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    ci_type: CiType | None = None
    vendor: str | None = None
    model: str | None = None
    protocol_pref: ProtocolPref | None = None
    allow_telnet: bool | None = None
    group_id: int | None = None
    credential_id: int | None = None
    tags: list[str] | None = None

    @field_validator("ip", "hostname")
    @classmethod
    def _valid_address(cls, value: str | None) -> str | None:
        return validate_asset_address(value)


class AssetListQuery(BaseModel):
    group_id: int | None = None
    ci_type: CiType | None = None
    status: str | None = None
    tag: str | None = None  # 按单个 tag 过滤
    search: str | None = None  # 名称/IP/主机名模糊
    limit: int = Field(default=100, ge=1, le=1000)
    offset: int = Field(default=0, ge=0)


# ===================================================================
# 资产关系
# ===================================================================

RelationType = Literal["depends_on", "deployed_on", "connects_to"]


class AssetRelationCreate(BaseModel):
    from_asset_id: int
    to_asset_id: int
    relation_type: RelationType


class AssetRelationResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    from_asset_id: int
    to_asset_id: int
    relation_type: RelationType
    created_at: Any


# ===================================================================
# 资产变更历史
# ===================================================================


class AssetVersionResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    asset_id: int
    changed_by_id: int | None = None
    change_reason: str | None = None
    before_snapshot: dict[str, Any]
    after_snapshot: dict[str, Any]
    diff: dict[str, Any]
    created_at: Any
