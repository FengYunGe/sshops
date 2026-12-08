"""P1/P2/P3 加固项单元测试。

覆盖：
- 批量作业准入上限（BULK_MAX_RUNNING_JOBS）
- 慢任务看门狗（超时告警、标记终态、只处理一次）
- 终态优先级（DB 取消 > 超时 > 用户取消）
- SFTP 上传流式大小预检
- 录制目录磁盘配额清理
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING, Any

import pytest

from app.config import reset_settings_for_testing
from app.exceptions import InvalidArgumentException
from app.services import bulk_executor
from app.services.bulk_executor import _ExecContext, _final_job_status

if TYPE_CHECKING:
    from pathlib import Path


def _clean_slots() -> None:
    while bulk_executor.admission_slots_used() > 0:
        bulk_executor.release_job_slot()


def test_admission_limit_rejects_over_capacity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BULK_MAX_RUNNING_JOBS", "2")
    reset_settings_for_testing()
    _clean_slots()
    try:
        assert bulk_executor.try_acquire_job_slot() is True
        assert bulk_executor.try_acquire_job_slot() is True
        assert bulk_executor.has_job_capacity() is False
        assert bulk_executor.try_acquire_job_slot() is False
        bulk_executor.release_job_slot()
        assert bulk_executor.admission_slots_used() == 1
        assert bulk_executor.try_acquire_job_slot() is True
    finally:
        _clean_slots()


def test_admission_zero_means_unlimited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BULK_MAX_RUNNING_JOBS", "0")
    reset_settings_for_testing()
    _clean_slots()
    try:
        for _ in range(50):
            assert bulk_executor.try_acquire_job_slot() is True
    finally:
        _clean_slots()


def test_final_status_priorities() -> None:
    counts = {"success": 0, "failed": 0, "blocked": 0, "skipped": 0, "unreachable": 0}
    # DB 已取消（跨进程取消）优先级最高
    assert (
        _final_job_status(
            stop_requested=True,
            db_status="cancelled",
            status_counts=counts,
            has_execution_error=False,
            result_count=0,
            runtime_exceeded=True,
        )
        == "cancelled"
    )
    # 看门狗强制收尾记为 failed，而不是 cancelled
    assert (
        _final_job_status(
            stop_requested=True,
            db_status=None,
            status_counts=counts,
            has_execution_error=False,
            result_count=1,
            runtime_exceeded=True,
        )
        == "failed"
    )
    # 普通用户取消
    assert (
        _final_job_status(
            stop_requested=True,
            db_status=None,
            status_counts=counts,
            has_execution_error=False,
            result_count=1,
        )
        == "cancelled"
    )


@pytest.mark.asyncio
async def test_watchdog_marks_runtime_exceeded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BULK_JOB_MAX_RUNTIME_SECONDS", "1")
    monkeypatch.setenv("BULK_WATCHDOG_GRACE_SECONDS", "0")
    reset_settings_for_testing()

    job_id = 987654
    ctx = _ExecContext(
        job_id=job_id,
        user_id=1,
        command="sleep 999",
        protocol="ssh",
        targets=[],
        semaphore=asyncio.Semaphore(1),
        error_strategy="continue_on_error",
        deadline=time.monotonic() - 5,
    )
    bulk_executor._job_contexts[job_id] = ctx

    marks: list[tuple[int, str, str]] = []
    audits: list[dict[str, Any]] = []
    finalized: list[tuple[int, str]] = []

    async def fake_mark(target_job_id: int, *, status: str, error_reason: str) -> int:
        marks.append((target_job_id, status, error_reason))
        return 1

    async def fake_finalize(target_job_id: int, *, status: str) -> bool:
        finalized.append((target_job_id, status))
        return True

    async def fake_audit(**kwargs: Any) -> None:
        audits.append(kwargs)

    monkeypatch.setattr(bulk_executor.job_repo, "mark_unfinished_targets", fake_mark)
    monkeypatch.setattr(bulk_executor.job_repo, "finalize_stuck_job", fake_finalize)
    monkeypatch.setattr(bulk_executor.audit_repo, "log_event", fake_audit)

    try:
        assert await bulk_executor.scan_slow_jobs() == 1
        assert ctx.runtime_exceeded is True
        assert ctx.stop_event.is_set() is True
        assert marks == [(job_id, "skipped", "job_runtime_exceeded")]
        # 看门狗必须同时强制父作业终态，避免执行器卡死时作业永久 running
        assert finalized == [(job_id, "failed")]
        assert audits and audits[0]["action"] == "job.runtime_exceeded"
        assert audits[0]["detail"]["parent_forced_terminal"] is True
        # 已处理过的作业不会被重复告警/重复写审计
        assert await bulk_executor.scan_slow_jobs() == 0
        assert len(marks) == 1
    finally:
        bulk_executor._job_contexts.pop(job_id, None)


@pytest.mark.asyncio
async def test_scheduler_job_defaults_follow_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """P1-2：调度器并发/misfire 语义必须来自配置，而不是硬编码。"""
    monkeypatch.setenv("SCHEDULER_MAX_INSTANCES", "2")
    monkeypatch.setenv("SCHEDULER_COALESCE", "false")
    monkeypatch.setenv("SCHEDULER_MISFIRE_GRACE_SECONDS", "7")
    reset_settings_for_testing()

    from app.services import scheduler_service as svc

    class _FakePool:
        async def fetch(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    monkeypatch.setattr(svc, "get_pool", lambda: _FakePool())

    async def fake_lock() -> None:
        return None

    async def fake_reload() -> int:
        return 0

    monkeypatch.setattr(svc, "_acquire_advisory_lock", fake_lock)
    monkeypatch.setattr(svc, "reload_enabled_jobs", fake_reload)

    await svc.start_scheduler()
    try:
        scheduler = svc.get_scheduler()
        assert scheduler is not None
        defaults = scheduler._job_defaults  # noqa: SLF001 - 校验配置传递的测试断言
        assert defaults["max_instances"] == 2
        assert defaults["coalesce"] is False
        assert defaults["misfire_grace_time"] == 7
    finally:
        await svc.shutdown_scheduler()


class _FakeRequest:
    """仅实现上传预检需要的 headers/stream。"""

    def __init__(self, headers: dict[str, str], chunks: list[bytes]) -> None:
        self.headers = headers
        self._chunks = chunks

    async def stream(self) -> Any:
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
async def test_sftp_upload_precheck_rejects_declared_size() -> None:
    from app.api.routes.sftp import _read_limited_body

    request = _FakeRequest({"content-length": "999"}, [b"x"])
    with pytest.raises(InvalidArgumentException):
        await _read_limited_body(request, 100)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_sftp_upload_precheck_rejects_invalid_length() -> None:
    from app.api.routes.sftp import _read_limited_body

    request = _FakeRequest({"content-length": "not-a-number"}, [b"x"])
    with pytest.raises(InvalidArgumentException):
        await _read_limited_body(request, 100)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_sftp_upload_precheck_rejects_stream_over_limit() -> None:
    from app.api.routes.sftp import _read_limited_body

    # 无 Content-Length（chunked）：按实际累计字节拦截
    request = _FakeRequest({}, [b"a" * 60, b"b" * 60])
    with pytest.raises(InvalidArgumentException):
        await _read_limited_body(request, 100)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_sftp_upload_precheck_accepts_within_limit() -> None:
    from app.api.routes.sftp import _read_limited_body

    request = _FakeRequest({"content-length": "6"}, [b"abc", b"def"])
    assert await _read_limited_body(request, 100) == b"abcdef"  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_recordings_quota_deletes_oldest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TERMINAL_RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setenv("TERMINAL_RECORDINGS_QUOTA_BYTES", "250")
    reset_settings_for_testing()

    base = time.time() - 1000
    for index in range(4):
        path = tmp_path / f"rec{index}.cast"
        path.write_bytes(b"x" * 100)
        os.utime(path, (base + index, base + index))

    from app.services import retention_service

    result = await retention_service.enforce_recordings_quota()
    # 400 > 250，清理到 90%（225）以内 → 删除最旧的 2 个
    assert result["deleted_files"] == 2
    assert result["bytes"] == 200
    assert not (tmp_path / "rec0.cast").exists()
    assert not (tmp_path / "rec1.cast").exists()
    assert (tmp_path / "rec2.cast").exists()
    assert (tmp_path / "rec3.cast").exists()


@pytest.mark.asyncio
async def test_recordings_quota_zero_disables_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TERMINAL_RECORDINGS_DIR", str(tmp_path))
    monkeypatch.setenv("TERMINAL_RECORDINGS_QUOTA_BYTES", "0")
    reset_settings_for_testing()

    path = tmp_path / "keep.cast"
    path.write_bytes(b"x" * 100)

    from app.services import retention_service

    result = await retention_service.enforce_recordings_quota()
    assert result["deleted_files"] == 0
    assert path.exists()
