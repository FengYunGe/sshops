"""第二轮健壮性守卫：跨进程取消、终态优先级、连接锁回收、Telnet 输出上限、配置校验。

这些用例对应"结果正确性"在异常/并发/长期运行场景下的前提，
与 test_stability_guards.py 互补，不依赖数据库。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.connectors.base import ConnectionParams

# ---------------------------------------------------------------------------
# 跨进程取消：DB 状态是唯一可靠信号
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_watcher_sets_event_when_db_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import bulk_executor

    async def fake_status(job_id: int) -> str:
        assert job_id == 42
        return "cancelled"

    monkeypatch.setattr(bulk_executor.job_repo, "get_job_status", fake_status)
    monkeypatch.setattr(bulk_executor, "_CANCEL_POLL_INTERVAL_SECONDS", 0.01)

    stop_event = asyncio.Event()
    await asyncio.wait_for(bulk_executor._watch_db_cancel(42, stop_event), timeout=1.0)
    assert stop_event.is_set()


@pytest.mark.asyncio
async def test_cancel_watcher_returns_immediately_if_already_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import bulk_executor

    calls = {"n": 0}

    async def fake_status(job_id: int) -> str:
        calls["n"] += 1
        return "running"

    monkeypatch.setattr(bulk_executor.job_repo, "get_job_status", fake_status)
    stop_event = asyncio.Event()
    stop_event.set()
    await asyncio.wait_for(bulk_executor._watch_db_cancel(1, stop_event), timeout=1.0)
    assert calls["n"] == 0, "已停止的作业不应再访问数据库"


@pytest.mark.asyncio
async def test_cancel_watcher_survives_db_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """数据库瞬时不可用不能让轮询任务崩溃（否则取消彻底失效）。"""
    from app.services import bulk_executor

    calls = {"n": 0}

    async def flaky_status(job_id: int) -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("db down")
        return "cancelled"

    monkeypatch.setattr(bulk_executor.job_repo, "get_job_status", flaky_status)
    monkeypatch.setattr(bulk_executor, "_CANCEL_POLL_INTERVAL_SECONDS", 0.01)

    stop_event = asyncio.Event()
    await asyncio.wait_for(bulk_executor._watch_db_cancel(1, stop_event), timeout=2.0)
    assert stop_event.is_set()
    assert calls["n"] >= 3


# ---------------------------------------------------------------------------
# 终态计算：取消优先，不能被 success 覆盖
# ---------------------------------------------------------------------------


def test_final_status_cancelled_wins_over_success() -> None:
    from app.services.bulk_executor import _final_job_status

    assert (
        _final_job_status(
            stop_requested=True,
            db_status="running",
            status_counts={"success": 3, "failed": 0, "blocked": 0, "skipped": 0},
            has_execution_error=False,
            result_count=3,
        )
        == "cancelled"
    )


def test_final_status_db_cancelled_prevents_overwrite() -> None:
    """跨进程取消时 stop_event 可能还没被轮询到，但 DB 已是 cancelled。"""
    from app.services.bulk_executor import _final_job_status

    assert (
        _final_job_status(
            stop_requested=False,
            db_status="cancelled",
            status_counts={"success": 2, "failed": 0, "blocked": 0, "skipped": 0},
            has_execution_error=False,
            result_count=2,
        )
        == "cancelled"
    )


def test_final_status_partial_and_failed() -> None:
    from app.services.bulk_executor import _final_job_status

    counts = {"success": 1, "failed": 1, "blocked": 0, "skipped": 0}
    assert (
        _final_job_status(
            stop_requested=False,
            db_status="running",
            status_counts=counts,
            has_execution_error=False,
            result_count=2,
        )
        == "partial_success"
    )
    assert (
        _final_job_status(
            stop_requested=False,
            db_status="running",
            status_counts={"success": 0, "failed": 2, "blocked": 0, "skipped": 0},
            has_execution_error=False,
            result_count=2,
        )
        == "failed"
    )


def test_final_status_skipped_is_not_success() -> None:
    """运行时限导致目标全部 skipped 时不能误报 success。"""
    from app.services.bulk_executor import _final_job_status

    assert (
        _final_job_status(
            stop_requested=False,
            db_status="running",
            status_counts={"success": 0, "failed": 0, "blocked": 0, "skipped": 3},
            has_execution_error=False,
            result_count=3,
        )
        == "failed"
    )
    assert (
        _final_job_status(
            stop_requested=False,
            db_status="running",
            status_counts={"success": 2, "failed": 0, "blocked": 0, "skipped": 1},
            has_execution_error=False,
            result_count=3,
        )
        == "partial_success"
    )


# ---------------------------------------------------------------------------
# SSH 目标锁回收：大量不可达主机不能撑爆锁表
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ssh_target_lock_removed_after_handshake_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors import ssh

    async def boom(params: ConnectionParams) -> Any:
        raise RuntimeError("handshake boom")

    params = ConnectionParams(host="203.0.113.77", port=2222, username="probe")
    monkeypatch.setattr(ssh, "_establish_ssh_client", boom)
    ssh._target_locks.pop(params.key, None)

    with pytest.raises(RuntimeError):
        await ssh.get_or_create_client(params)

    assert params.key not in ssh._target_locks, "握手失败后必须清理目标锁，避免无界增长"
    assert params.key not in ssh._pool


# ---------------------------------------------------------------------------
# Telnet 输出上限：设备无限输出不能打满内存
# ---------------------------------------------------------------------------


class _FakeTelnetReader:
    def __init__(self, chunks: list[str]) -> None:
        self._chunks = list(chunks)

    async def read(self, _size: int) -> str:
        if not self._chunks:
            return ""
        return self._chunks.pop(0)


# ---------------------------------------------------------------------------
# 目标选择器必须显式：空选择器 = 对全部可见资产执行（高风险）
# ---------------------------------------------------------------------------


def test_empty_target_selector_rejected() -> None:
    from pydantic import ValidationError

    from app.schemas.bulk import BulkCommandRequest

    with pytest.raises(ValidationError, match="目标选择条件"):
        BulkCommandRequest(command="uptime", targets={})

    # 只要有一个条件就允许
    req = BulkCommandRequest(command="uptime", targets={"asset_ids": [1]})
    assert req.targets.asset_ids == [1]


def test_rolling_requires_batch_size() -> None:
    from pydantic import ValidationError

    from app.schemas.bulk import BulkCommandRequest

    with pytest.raises(ValidationError, match="batch_size"):
        BulkCommandRequest(command="uptime", strategy="rolling", targets={"asset_ids": [1]})

    req = BulkCommandRequest(command="uptime", strategy="rolling", batch_size=5, targets={"asset_ids": [1]})
    assert req.batch_size == 5


def test_scheduled_job_requires_target_selector() -> None:
    from pydantic import ValidationError

    from app.schemas.scheduled import ScheduledJobCreate

    with pytest.raises(ValidationError, match="target_selector"):
        ScheduledJobCreate(
            name="x", job_type="bulk_command", command="uptime", target_selector={}, cron_expression="0 * * * *"
        )


@pytest.mark.asyncio
async def test_telnet_read_until_prompt_caps_output() -> None:
    from app.connectors.telnet import TelnetConnector

    reader = _FakeTelnetReader(["a" * 80, "b" * 80, "done$"])
    connector = TelnetConnector(ConnectionParams(host="h", port=23, username="u"))
    output = await connector._read_until_prompt(reader, None, max_time=1.0, output_limit=100)

    assert output.startswith("a" * 80 + "b" * 20)
    assert "已截断" in output
    # 截断后不再保留后续字节
    assert "b" * 21 not in output
