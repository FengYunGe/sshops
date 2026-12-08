"""命令规则 + 命令日志 Pydantic 校验模型。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .base import RecordModel


class RuleAction(StrEnum):
    """规则处置类型。"""

    BLOCK = "block"
    CONFIRM = "confirm"
    WARN = "warn"


class RuleScope(StrEnum):
    """规则作用范围。"""

    ALL = "all"
    BULK = "bulk"
    TERMINAL = "terminal"


# ---------------------------------------------------------------------------
# Command Rules
# ---------------------------------------------------------------------------


class CommandRuleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    action: RuleAction
    pattern: str = Field(..., min_length=1, max_length=2048)
    description: str | None = Field(default=None, max_length=512)
    scope: RuleScope = RuleScope.ALL
    enabled: bool = True


class CommandRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    action: RuleAction | None = None
    pattern: str | None = Field(default=None, min_length=1, max_length=2048)
    description: str | None = Field(default=None, max_length=512)
    scope: RuleScope | None = None
    enabled: bool | None = None


class CommandRuleResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    action: str
    pattern: str
    description: str | None = None
    scope: str
    enabled: bool
    created_by_id: int | None = None
    created_at: Any
    updated_at: Any


# ---------------------------------------------------------------------------
# 命令日志（只读展示模型）
# ---------------------------------------------------------------------------


class CommandLogResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int | None = None
    asset_id: int | None = None
    session_id: str | None = None
    command: str | None = None  # 已脱敏
    risk_rule_id: int | None = None
    risk_action: str | None = None
    result_status: str | None = None
    channel: str
    insecure_channel: bool = False
    executed_at: Any
