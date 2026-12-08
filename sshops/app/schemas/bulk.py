"""批量执行 Pydantic 校验模型。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .base import RecordModel


class ExecutionStrategy(StrEnum):
    """批量执行策略。"""

    PARALLEL = "parallel"
    SERIAL = "serial"
    ROLLING = "rolling"


class JobStatus(StrEnum):
    """批量作业状态机。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL_SUCCESS = "partial_success"
    CANCELLED = "cancelled"


class JobType(StrEnum):
    BULK_COMMAND = "bulk_command"
    BULK_SCRIPT = "bulk_script"


class ErrorStrategy(StrEnum):
    CONTINUE_ON_ERROR = "continue_on_error"
    STOP_ON_ERROR = "stop_on_error"


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------


class TargetSelector(BaseModel):
    """目标资产选择器（前端按条件筛选）。"""

    asset_ids: list[int] | None = None
    group_ids: list[int] | None = None
    tags: list[str] | None = None
    ci_type: str | None = None
    # 最终快照（执行前由后端保存）
    resolved_asset_ids: list[int] | None = None

    @model_validator(mode="after")
    def _require_at_least_one_selector(self) -> TargetSelector:
        """必须显式指定目标条件。

        空选择器会退化为"全部可见资产"：对有全局授权的管理员等于一键对全库执行，
        与 Ansible 必须提供 host pattern 的安全语义冲突。宁可直接拒绝。
        """
        if not (self.asset_ids or self.group_ids or self.tags or self.ci_type):
            raise ValueError("必须至少指定一种目标选择条件（asset_ids/group_ids/tags/ci_type）")
        return self


class BulkCommandRequest(BaseModel):
    """批量直接执行命令。"""

    command: str = Field(..., min_length=1, max_length=8192)
    targets: TargetSelector
    strategy: ExecutionStrategy = ExecutionStrategy.PARALLEL
    max_concurrency: int = Field(default=20, ge=1, le=100)
    batch_size: int | None = Field(default=None, ge=1, le=1000)
    batch_delay_seconds: float | None = Field(default=None, ge=0.0, le=300.0)
    error_strategy: ErrorStrategy = ErrorStrategy.CONTINUE_ON_ERROR
    batch_failure_threshold: float | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_rolling(self) -> BulkCommandRequest:
        # rolling 缺少 batch_size 会在后台执行时才失败：提前到请求校验，避免创建必然失败的作业
        if self.strategy is ExecutionStrategy.ROLLING and not self.batch_size:
            raise ValueError("rolling 策略必须指定 batch_size（>=1）")
        return self


class BulkScriptRequest(BaseModel):
    """批量执行脚本。"""

    script_id: int
    script_version: int | None = None  # None = 最新版
    parameters: dict[str, Any] = Field(default_factory=dict)
    targets: TargetSelector
    strategy: ExecutionStrategy = ExecutionStrategy.PARALLEL
    max_concurrency: int = Field(default=20, ge=1, le=100)
    batch_size: int | None = Field(default=None, ge=1, le=1000)
    batch_delay_seconds: float | None = Field(default=None, ge=0.0, le=300.0)
    error_strategy: ErrorStrategy = ErrorStrategy.CONTINUE_ON_ERROR
    batch_failure_threshold: float | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_rolling(self) -> BulkScriptRequest:
        if self.strategy is ExecutionStrategy.ROLLING and not self.batch_size:
            raise ValueError("rolling 策略必须指定 batch_size（>=1）")
        return self


# ---------------------------------------------------------------------------
# 响应模型
# ---------------------------------------------------------------------------


class TargetExecutionResult(RecordModel):
    job_execution_target_id: int | None = None
    asset_id: int
    asset_name: str | None = None
    status: str  # success / failed / blocked / skipped
    exit_code: int | None = None
    error_reason: str | None = None  # connection_error / auth_failed / rule_blocked / ...
    error_class: str | None = None  # unreachable / auth / host_key / rule / execution / internal / credential / other
    attempts: int = 0  # 实际尝试次数（1 = 未重试）
    stdout_preview: str | None = None  # 前 2KB
    stderr_preview: str | None = None
    duration_ms: float | None = None


class BulkJobResponse(RecordModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    job_type: str
    status: str
    total_targets: int = 0
    success_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    blocked_count: int = 0
    # failed_count 的子集：因主机不可达而失败的目标数，不是独立状态
    unreachable_count: int = 0
    execution_strategy: str
    max_concurrency: int = 20
    started_at: Any | None = None
    finished_at: Any | None = None
    command: str | None = None
    script_id: int | None = None
    script_version: int | None = None


class BulkJobListQuery(BaseModel):
    status: str | None = None
    user_id: int | None = None
    limit: int = 50
    offset: int = 0
