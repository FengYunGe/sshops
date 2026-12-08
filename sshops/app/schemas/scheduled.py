"""Scheduled Jobs Pydantic 校验模型。"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .base import RecordModel

# cron 单字段允许字符：数字、大小写字母（星期/月份名）、* - / ? L W # ,
# 显式拒绝 ; $ ` ( ) | & > < \ 等 shell 元字符，防止命名 weekday 后缀注入。
_CRON_FIELD_RE = re.compile(r"^[A-Za-z0-9*\-/?LW#,]+$")


def validate_cron_expression(expr: str) -> list[str]:
    """严格校验 cron 表达式：5 或 6 段，且每段仅含合法字符。"""
    parts = expr.strip().split()
    if len(parts) not in (5, 6):
        raise ValueError(f"Expected 5 or 6 fields, got {len(parts)}")
    for idx, part in enumerate(parts, start=1):
        if not _CRON_FIELD_RE.match(part):
            raise ValueError(f"Invalid character in cron field {idx}: {part!r}")
        # '#' 表示该字段第 N 次出现，必须紧跟纯数字且其后无其他字符；
        # 拒绝 MON-FRI##id、MON#id 等被 CronTrigger 宽松接受的畸形输入。
        if "#" in part and not re.match(r"^[^#]+#\d+$", part):
            raise ValueError(f"Invalid '#' usage in cron field {idx}: {part!r}")
    return parts


def _selector_has_condition(selector: dict[str, Any]) -> bool:
    """目标选择器是否至少包含一个显式条件。"""
    return any(selector.get(key) for key in ("asset_ids", "group_ids", "tags", "ci_type"))


class OverlapPolicy(StrEnum):
    SKIP = "skip"
    QUEUE = "queue"


class ScheduledJobType(StrEnum):
    BULK_COMMAND = "bulk_command"
    BULK_SCRIPT = "bulk_script"


class ScheduledJobCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)
    job_type: ScheduledJobType
    command: str | None = Field(default=None, max_length=8192)
    script_id: int | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    target_selector: dict[str, Any]
    cron_expression: str = Field(..., min_length=1, max_length=128)
    timezone: str = "UTC"
    overlap_policy: OverlapPolicy = OverlapPolicy.SKIP
    retry_count: int = Field(default=0, ge=0, le=5)
    retry_backoff_base: float = Field(default=1.0, ge=0.1, le=60.0)
    retry_jitter: float = Field(default=0.0, ge=0.0, le=1.0)
    webhook_url: str | None = Field(default=None, max_length=512)
    failure_threshold: int = Field(default=0, ge=0, le=10)
    enabled: bool = True

    @field_validator("cron_expression")
    @classmethod
    def _validate_cron(cls, v: str) -> str:
        """严格 cron 校验：5/6 段，且每段仅含合法字符（拒绝 shell 元字符）。"""
        validate_cron_expression(v)
        return v.strip()

    @model_validator(mode="after")
    def _require_target_selector(self) -> ScheduledJobCreate:
        # 空选择器 = 每周期对全部可见资产执行：定时任务比手动批量更危险，
        # 必须在创建时拒绝，而不是等第一次触发时才解析成全量目标。
        if not _selector_has_condition(self.target_selector):
            raise ValueError("target_selector 必须至少包含 asset_ids/group_ids/tags/ci_type 之一")
        return self


class ScheduledJobUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)
    target_selector: dict[str, Any] | None = None
    cron_expression: str | None = None
    timezone: str | None = None
    overlap_policy: OverlapPolicy | None = None
    retry_count: int | None = Field(default=None, ge=0, le=5)
    retry_backoff_base: float | None = Field(default=None, ge=0.1, le=60.0)
    retry_jitter: float | None = Field(default=None, ge=0.0, le=1.0)
    webhook_url: str | None = Field(default=None, max_length=512)
    failure_threshold: int | None = Field(default=None, ge=0, le=10)
    enabled: bool | None = None
    # 动态目标选择器变更

    @field_validator("cron_expression")
    @classmethod
    def _validate_cron(cls, v: str | None) -> str | None:
        if v is None:
            return None
        validate_cron_expression(v)
        return v.strip()

    @model_validator(mode="after")
    def _validate_selector_if_present(self) -> ScheduledJobUpdate:
        if self.target_selector is not None and not _selector_has_condition(self.target_selector):
            raise ValueError("target_selector 必须至少包含 asset_ids/group_ids/tags/ci_type 之一")
        return self


class ScheduledJobResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    name: str
    description: str | None = None
    job_type: str
    command: str | None = None
    script_id: int | None = None
    parameters: dict[str, Any]
    target_selector: dict[str, Any]
    cron_expression: str
    timezone: str
    overlap_policy: str
    retry_count: int
    retry_backoff_base: float
    retry_jitter: float
    enabled: bool
    next_run_at: Any | None = None
    last_run_at: Any | None = None
    failure_threshold: int
    consecutive_failures: int
    created_at: Any
    updated_at: Any


class CronPreviewResponse(RecordModel):
    """cron 表达式解析结果 + 未来 N 次触发时间。"""

    valid: bool
    error: str | None = None
    next_5_runs: list[str] = Field(default_factory=list)


class ImmediateTriggerRequest(BaseModel):
    """立即执行（不受 cron 限制）。"""

    reason: str = "manual_trigger"
    force: bool = False  # 即使 overlap 也强制执行
