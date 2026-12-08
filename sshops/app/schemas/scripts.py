"""脚本库 Pydantic 校验模型。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .base import RecordModel


class ScriptParam(BaseModel):
    """脚本参数定义。"""

    name: str = Field(..., min_length=1, max_length=64)
    required: bool = False
    type: str = "string"  # string / integer / boolean
    default: Any = None
    description: str | None = Field(default=None, max_length=256)


class ScriptCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)
    parameters: list[ScriptParam] = Field(default_factory=list)
    content: str = Field(..., min_length=1, max_length=65536)
    change_summary: str | None = Field(default=None, max_length=256)


class ScriptUpdate(BaseModel):
    description: str | None = Field(default=None, max_length=512)
    parameters: list[ScriptParam] | None = None
    enabled: bool | None = None


class ScriptVersionCreate(BaseModel):
    content: str = Field(..., min_length=1, max_length=65536)
    change_summary: str | None = Field(default=None, max_length=256)


class ScriptResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str | None = None
    parameters: list[dict[str, Any]] = Field(default_factory=list)
    latest_version: int = 1
    enabled: bool = True
    created_by_id: int | None = None
    created_at: Any
    updated_at: Any


class ScriptVersionResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    script_id: int
    version: int
    content: str
    change_summary: str | None = None
    created_by_id: int | None = None
    created_at: Any
