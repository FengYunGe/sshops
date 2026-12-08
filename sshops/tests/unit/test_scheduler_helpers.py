"""调度器辅助函数（cron 解析、时区解析）的单元测试。"""

from __future__ import annotations

from datetime import UTC
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.exceptions import InvalidArgumentException
from app.services import scheduler_jobs, scheduler_service
from app.services.scheduler_service import _parse_cron_fields, _resolve_timezone


def _job_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": 61,
        "name": "演示任务",
        "job_type": "bulk_command",
        "command": "uptime",
        "script_id": None,
        "parameters": {},
        "target_selector": {"asset_ids": [181]},
        "failure_threshold": 0,
        "consecutive_failures": 0,
        "retry_count": 0,
        "retry_backoff_base": 1.0,
        "retry_jitter": 0.0,
        "user_id": 1,
        "overlap_policy": "skip",
    }
    row.update(overrides)
    return row


def test_parse_cron_five_fields_prepends_seconds() -> None:
    assert _parse_cron_fields("*/5 * * * *") == ("0", "*/5", "*", "*", "*", "*")
    assert _parse_cron_fields("0 2 * * *") == ("0", "0", "2", "*", "*", "*")


def test_parse_cron_six_fields_kept_as_is() -> None:
    assert _parse_cron_fields("30 0 2 * * *") == ("30", "0", "2", "*", "*", "*")


def test_resolve_timezone_valid() -> None:
    tz = _resolve_timezone("Asia/Shanghai")
    assert isinstance(tz, ZoneInfo)
    assert tz.key == "Asia/Shanghai"


def test_resolve_timezone_fallbacks_to_utc() -> None:
    assert _resolve_timezone("Not/AZone") == UTC
    assert _resolve_timezone("") == UTC


# ---------------------------------------------------------------------------
# 前置失败（目标解析失败）必须进入熔断计数，而不是静默 ERROR
# ---------------------------------------------------------------------------


async def test_target_resolution_failure_records_consecutive_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    meta_calls: list[tuple[int, dict[str, Any]]] = []
    disabled_calls: list[tuple[int, dict[str, Any]]] = []
    audit_calls: list[dict[str, Any]] = []

    async def fake_resolve(**_kwargs: Any) -> list[dict[str, Any]]:
        raise InvalidArgumentException("没有匹配目标选择器的资产")

    async def fake_meta(job_id: int, **kwargs: Any) -> None:
        meta_calls.append((job_id, kwargs))

    async def fake_update(job_id: int, **kwargs: Any) -> None:
        disabled_calls.append((job_id, kwargs))

    async def fake_audit(**kwargs: Any) -> None:
        audit_calls.append(kwargs)

    monkeypatch.setattr(scheduler_jobs.bulk_executor, "resolve_target_assets", fake_resolve)
    monkeypatch.setattr(scheduler_jobs.schedule_repo, "update_scheduler_meta", fake_meta)
    monkeypatch.setattr(scheduler_jobs.schedule_repo, "update_scheduled_job", fake_update)
    monkeypatch.setattr(scheduler_jobs.audit_repo, "log_event", fake_audit)

    with pytest.raises(scheduler_jobs._SkipExecException):
        await scheduler_jobs._run_inner(_job_row(), manual=False)

    assert meta_calls == [(61, {"consecutive_failures": 1})]
    assert disabled_calls == [], "未达阈值不得停用任务"
    assert audit_calls == []


async def test_target_resolution_failure_auto_disables_at_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled_calls: list[tuple[int, dict[str, Any]]] = []
    audit_calls: list[dict[str, Any]] = []
    unregistered: list[int] = []

    async def fake_resolve(**_kwargs: Any) -> list[dict[str, Any]]:
        raise InvalidArgumentException("没有匹配目标选择器的资产")

    async def fake_meta(_job_id: int, **_kwargs: Any) -> None:
        return None

    async def fake_update(job_id: int, **kwargs: Any) -> None:
        disabled_calls.append((job_id, kwargs))

    async def fake_audit(**kwargs: Any) -> None:
        audit_calls.append(kwargs)

    async def fake_unregister(job_id: int) -> None:
        unregistered.append(job_id)

    monkeypatch.setattr(scheduler_jobs.bulk_executor, "resolve_target_assets", fake_resolve)
    monkeypatch.setattr(scheduler_jobs.schedule_repo, "update_scheduler_meta", fake_meta)
    monkeypatch.setattr(scheduler_jobs.schedule_repo, "update_scheduled_job", fake_update)
    monkeypatch.setattr(scheduler_jobs.audit_repo, "log_event", fake_audit)
    monkeypatch.setattr(scheduler_service, "unregister_job", fake_unregister)

    with pytest.raises(scheduler_jobs._SkipExecException):
        await scheduler_jobs._run_inner(_job_row(failure_threshold=1), manual=False)

    assert disabled_calls == [(61, {"enabled": False})]
    assert unregistered == [61]
    assert audit_calls and audit_calls[0]["action"] == "scheduler.auto_disabled"


async def test_execute_scheduled_job_returns_zero_for_timer_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get(_job_id: int) -> dict[str, Any]:
        return _job_row()

    async def fake_inner(_row: Any, *, manual: bool) -> int:
        raise scheduler_jobs._SkipExecException("目标解析失败：没有匹配目标选择器的资产")

    monkeypatch.setattr(scheduler_jobs.schedule_repo, "get_scheduled_job", fake_get)
    monkeypatch.setattr(scheduler_jobs, "_run_inner", fake_inner)

    # 定时触发：跳过不抛异常（避免 APScheduler 每周期打 ERROR 堆栈）
    assert await scheduler_jobs.execute_scheduled_job(scheduled_job_id=61) == 0

    # 手动触发：转为 400 让用户看到明确原因
    with pytest.raises(InvalidArgumentException):
        await scheduler_jobs.execute_scheduled_job(scheduled_job_id=61, manual=True)


async def test_execution_record_creation_failure_counts_and_skips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """创建执行记录失败也必须计数，不能留下永久 pending 的作业。"""
    meta_calls: list[tuple[int, dict[str, Any]]] = []

    async def fake_resolve(**_kwargs: Any) -> list[dict[str, Any]]:
        return [{"asset_id": 198, "asset_name": "test-host", "group_id": None, "id": 198, "host": "10.0.0.1"}]

    async def fake_create(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("insert failed")

    async def fake_meta(job_id: int, **kwargs: Any) -> None:
        meta_calls.append((job_id, kwargs))

    monkeypatch.setattr(scheduler_jobs.bulk_executor, "resolve_target_assets", fake_resolve)
    monkeypatch.setattr(scheduler_jobs.job_repo, "create_job_execution", fake_create)
    monkeypatch.setattr(scheduler_jobs.schedule_repo, "update_scheduler_meta", fake_meta)

    with pytest.raises(scheduler_jobs._SkipExecException):
        await scheduler_jobs._run_inner(_job_row(), manual=False)

    assert meta_calls == [(61, {"consecutive_failures": 1})]
