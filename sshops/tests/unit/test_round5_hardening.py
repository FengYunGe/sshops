"""第五轮加固项单元测试（对齐 Ansible 控制面语义）。

覆盖：
- 批量作业规则快照只加载一次（避免逐目标查库）
- 同作业凭证只解密一次
- 看门狗强制父作业终态（见 test_p1_p3_guards 的更新断言）
- SFTP 下载按实际字节流式限流
- `update_job_execution` 列白名单（SQL 标识符注入防护）
- 终端会话全局上限
- overlap_policy=queue 有限等待
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.config import reset_settings_for_testing
from app.exceptions import InvalidArgumentException
from app.services import bulk_executor
from app.services.bulk_executor import _credential_cached, _ExecContext, _rules_for_job


def _ctx() -> _ExecContext:
    return _ExecContext(
        job_id=1,
        user_id=1,
        command="uptime",
        protocol="ssh",
        targets=[],
        semaphore=asyncio.Semaphore(1),
        error_strategy="continue_on_error",
    )


# ---------------------------------------------------------------------------
# 控制端数据只解析一次（Ansible: play 级解析，而不是 host 级重复读取）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rules_snapshot_loaded_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_load(scope: str) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return [{"id": 1, "pattern": "^rm ", "action": "block", "name": "no-rm"}]

    monkeypatch.setattr(bulk_executor.command_engine, "load_rules_for_scope", fake_load)

    ctx = _ctx()
    results = await asyncio.gather(*[_rules_for_job(ctx) for _ in range(20)])
    assert calls == 1, "规则快照在一个作业内只能加载一次"
    assert all(r is results[0] for r in results)


@pytest.mark.asyncio
async def test_rules_snapshot_distinguishes_empty_from_unloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_load(scope: str) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr(bulk_executor.command_engine, "load_rules_for_scope", fake_load)

    ctx = _ctx()
    assert await _rules_for_job(ctx) == []
    assert await _rules_for_job(ctx) == []
    assert calls == 1, "空规则列表也必须缓存，不能每次重新查库"


@pytest.mark.asyncio
async def test_credential_decrypted_once_per_job(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_get(credential_id: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"credential_id": credential_id, "username": "root", "password": "secret"}

    monkeypatch.setattr(bulk_executor, "get_credential_for_connector", fake_get)

    ctx = _ctx()
    results = await asyncio.gather(*[_credential_cached(ctx, 7) for _ in range(20)])
    assert calls == 1, "同一作业同一凭据只能查库+解密一次"
    assert all(r["credential_id"] == 7 for r in results)


# ---------------------------------------------------------------------------
# 准入槽位归属：看门狗可代为释放，且不会重复扣减
# ---------------------------------------------------------------------------


def test_slot_release_by_job_is_idempotent() -> None:
    while bulk_executor.admission_slots_used() > 0:
        bulk_executor.release_job_slot()

    assert bulk_executor.try_acquire_job_slot() is True
    bulk_executor.register_job_slot(424242)
    try:
        # 看门狗先释放（作业已强制终态）
        assert bulk_executor.release_job_slot_for(424242) is True
        assert bulk_executor.admission_slots_used() == 0
        # 执行器 finally 再次释放：必须幂等，不能把计数减成负数
        assert bulk_executor.release_job_slot_for(424242) is False
        assert bulk_executor.admission_slots_used() == 0
    finally:
        bulk_executor._slot_holders.pop(424242, None)


# ---------------------------------------------------------------------------
# 父作业更新列白名单
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_job_execution_rejects_unknown_column() -> None:
    from app.repositories import bulk_jobs as job_repo

    with pytest.raises(ValueError):
        await job_repo.update_job_execution(1, status="failed", evil_column="x")


def test_validate_job_update_fields_accepts_known_columns() -> None:
    from app.repositories.bulk_jobs import validate_job_update_fields

    validate_job_update_fields(
        {
            "status": "failed",
            "finished_at": object(),
            "success_count": 1,
            "failed_count": 2,
            "blocked_count": 0,
            "skipped_count": 0,
            "unreachable_count": 0,
            "started_at": object(),
        }
    )


# ---------------------------------------------------------------------------
# SFTP 下载按实际字节限流
# ---------------------------------------------------------------------------


class _FakeRemoteFile:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, size: int) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


@pytest.mark.asyncio
async def test_sftp_capped_read_rejects_actual_oversize() -> None:
    from app.services.sftp_service import _read_sftp_capped

    fh = _FakeRemoteFile([b"a" * 8, b"b" * 8])
    with pytest.raises(InvalidArgumentException):
        await _read_sftp_capped(fh, 10, "下载 /tmp/file")


@pytest.mark.asyncio
async def test_sftp_capped_read_accepts_within_limit() -> None:
    from app.services.sftp_service import _read_sftp_capped

    fh = _FakeRemoteFile([b"abc", b"def"])
    assert await _read_sftp_capped(fh, 100, "下载 /tmp/file") == b"abcdef"


# ---------------------------------------------------------------------------
# 终端会话全局上限（对齐 Ansible forks）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_terminal_global_session_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERMINAL_MAX_SESSIONS_PER_USER", "10")
    monkeypatch.setenv("TERMINAL_MAX_SESSIONS_TOTAL", "1")
    reset_settings_for_testing()
    monkeypatch.setattr("app.services.terminal_service._session_counts", {})
    monkeypatch.setattr("app.services.terminal_service._total_sessions", 0)

    from app.services import terminal_service

    try:
        await terminal_service._acquire_session_slot(1)
        with pytest.raises(InvalidArgumentException):
            await terminal_service._acquire_session_slot(2)
        await terminal_service._release_session_slot(1)
        await terminal_service._acquire_session_slot(2)
        await terminal_service._release_session_slot(2)
        assert terminal_service.active_session_count() == 0
    finally:
        reset_settings_for_testing()


# ---------------------------------------------------------------------------
# overlap_policy=queue 有限等待
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overlap_queue_wait_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCHEDULER_OVERLAP_QUEUE_TIMEOUT_SECONDS", "1")
    reset_settings_for_testing()

    from app.services import scheduler_jobs

    row = {"id": 4321, "name": "queue-test", "overlap_policy": "queue"}
    lock = scheduler_jobs._get_overlap_lock(4321)
    await lock.acquire()

    async def fake_get(_job_id: int) -> dict[str, Any]:
        return row

    monkeypatch.setattr(scheduler_jobs.schedule_repo, "get_scheduled_job", fake_get)

    started = time.monotonic()
    try:
        assert await scheduler_jobs.execute_scheduled_job(scheduled_job_id=4321, manual=False) == 0
    finally:
        lock.release()
        scheduler_jobs._overlap_locks.pop(4321, None)
        reset_settings_for_testing()

    elapsed = time.monotonic() - started
    assert 0.9 <= elapsed < 5.0, "排队等待必须有明确上限，不能无限阻塞"
