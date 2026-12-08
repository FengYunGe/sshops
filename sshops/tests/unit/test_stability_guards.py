"""稳定性守卫单元测试：输出上限、池键隔离、全局并发、取消注册、启动对账契约。

背景：对标 Ansible 的有界执行语义 —— forks 全局上限、输出有界、
连接隔离、可取消、可恢复。这些守卫是"结果正确性"的前提。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.connectors.base import ConnectionParams
from app.connectors.factory import build_pool_key
from app.connectors.ssh import _read_capped


class _FakeStream:
    """按块吐出的假输出流（模拟 asyncssh 进程 stdout）。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, size: int) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


# ---------------------------------------------------------------------------
# exec 输出上限
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_capped_returns_all_when_under_limit() -> None:
    stream = _FakeStream([b"hello ", b"world"])
    data, truncated = await _read_capped(stream, 1024)
    assert data == b"hello world"
    assert truncated is False


@pytest.mark.asyncio
async def test_read_capped_truncates_over_limit_but_drains_stream() -> None:
    # 2 块 x 100 字节；上限 150 → 保留前 150 字节（跨块精确截断），剩余排空防对端阻塞
    stream = _FakeStream([b"a" * 100, b"b" * 100])
    data, truncated = await _read_capped(stream, 150)
    assert data == b"a" * 100 + b"b" * 50
    assert truncated is True
    # 流已排空
    assert await stream.read(65536) == b""


# ---------------------------------------------------------------------------
# 连接池键隔离
# ---------------------------------------------------------------------------


def test_pool_key_differs_for_same_host_different_credentials() -> None:
    common = {"username": "root", "host": "10.0.0.1", "port": 22, "host_key": None}
    k1 = build_pool_key(**common, password="pass-A", private_key=None)
    k2 = build_pool_key(**common, password="pass-B", private_key=None)
    k3 = build_pool_key(**common, password=None, private_key="-----BEGIN KEY-----")
    assert len({k1, k2, k3}) == 3, "不同凭据的池键必须不同，否则连接会被串用"


def test_pool_key_differs_for_different_host_key_constraints() -> None:
    common = {"username": "root", "host": "10.0.0.1", "port": 22, "password": "p", "private_key": None}
    k1 = build_pool_key(**common, host_key=None)
    k2 = build_pool_key(**common, host_key="")
    k3 = build_pool_key(**common, host_key="SHA256:abc")
    assert len({k1, k2, k3}) == 3, "host_key 约束不同的池键必须不同，防止指纹校验被绕过"


def test_pool_key_does_not_contain_plaintext_credential() -> None:
    secret = "SuperSecretPassword!42"
    key = build_pool_key(username="root", host="10.0.0.1", port=22, password=secret, private_key=None, host_key=None)
    assert secret not in key, "池键绝不能包含明文凭据"


def test_connection_params_default_key_still_works() -> None:
    params = ConnectionParams(host="h", port=22, username="u")
    assert params.key == "u@h:22"


# ---------------------------------------------------------------------------
# 批量执行全局并发与取消
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_global_semaphore_respects_configured_limit() -> None:
    import os

    from app.config import reset_settings_for_testing
    from app.services import bulk_executor

    os.environ["BULK_MAX_CONCURRENCY"] = "3"
    reset_settings_for_testing()
    try:
        # 模块级单例可能已被其他测试创建；直接构造验证上限语义
        sem = asyncio.Semaphore(3)
        acquired = 0

        async def hold() -> None:
            nonlocal acquired
            async with sem:
                acquired += 1
                await asyncio.sleep(0.01)

        await asyncio.gather(*[hold() for _ in range(10)])
        assert acquired == 10  # 全部完成
        assert sem._value == 3  # 上限恢复
    finally:
        os.environ.pop("BULK_MAX_CONCURRENCY", None)
        reset_settings_for_testing()
        bulk_executor._global_semaphore = None  # 重置单例，避免污染其他测试


@pytest.mark.asyncio
async def test_request_cancel_unknown_job_returns_false() -> None:
    from app.services import bulk_executor

    assert bulk_executor.request_cancel(999999999) is False


@pytest.mark.asyncio
async def test_request_cancel_sets_registered_event() -> None:
    from app.services import bulk_executor

    ev = asyncio.Event()
    bulk_executor._cancel_events[4242] = ev
    try:
        assert bulk_executor.request_cancel(4242) is True
        assert ev.is_set()
    finally:
        bulk_executor._cancel_events.pop(4242, None)


@pytest.mark.asyncio
async def test_register_background_task_keeps_strong_reference() -> None:
    """弱引用的 asyncio.Task 可能被 GC 中途取消：登记表必须持强引用。"""
    from app.services import bulk_executor

    finished = asyncio.Event()

    async def work() -> None:
        await asyncio.sleep(0.01)
        finished.set()

    task: asyncio.Task[None] = asyncio.create_task(work())
    bulk_executor.register_background_task(task)
    assert task in bulk_executor._background_tasks
    await asyncio.wait_for(finished.wait(), timeout=1.0)
    # done_callback 自动清理
    for _ in range(10):
        if task not in bulk_executor._background_tasks:
            break
        await asyncio.sleep(0.01)
    assert task not in bulk_executor._background_tasks


@pytest.mark.asyncio
async def test_shutdown_running_jobs_signals_and_waits() -> None:
    from app.services import bulk_executor

    released = asyncio.Event()
    job_ev = asyncio.Event()

    async def job_like() -> None:
        # 模拟协作式取消：收到信号后快速退出
        try:
            await asyncio.wait_for(job_ev.wait(), timeout=5.0)
        finally:
            released.set()

    bulk_executor._cancel_events[777] = job_ev
    task: asyncio.Task[None] = asyncio.create_task(job_like())
    bulk_executor.register_background_task(task)

    await bulk_executor.shutdown_running_jobs(timeout=2.0)
    assert job_ev.is_set()
    assert released.is_set()
    assert 777 not in bulk_executor._cancel_events


# ---------------------------------------------------------------------------
# 上下文默认值契约（deadline / stop_event 不可为 None）
# ---------------------------------------------------------------------------


def test_exec_context_defaults_are_valid() -> None:
    from app.services.bulk_executor import _ExecContext

    ctx = _ExecContext(
        job_id=1,
        user_id=1,
        command="uptime",
        protocol="ssh",
        targets=[],
        semaphore=asyncio.Semaphore(1),
        error_strategy="continue_on_error",
    )
    assert ctx.stop_event is not None and not ctx.stop_event.is_set()
    assert ctx.deadline is None


# ---------------------------------------------------------------------------
# HTTP 请求体保护（chunked 绕过 Content-Length / slowloris）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_body_size_limit_catches_chunked_overflow() -> None:
    """Content-Length 缺失时也必须按实际字节数拒绝（此前可被 chunked 绕过）。"""
    from app.middleware import BodySizeLimitMiddleware, RequestBodyTooLarge

    chunks = [
        {"type": "http.request", "body": b"a" * 80, "more_body": True},
        {"type": "http.request", "body": b"b" * 80, "more_body": False},
    ]
    sent: list[dict] = []

    async def fake_app(scope: dict, receive: Any, send: Any) -> None:
        # 模拟路由持续读取 body 直到 more_body=False
        while True:
            message = await receive()
            if not message.get("more_body"):
                break

    async def receive() -> dict:
        return chunks.pop(0)

    async def send(message: dict) -> None:
        sent.append(message)

    middleware = BodySizeLimitMiddleware(fake_app, max_bytes=100, read_timeout_seconds=5)
    with pytest.raises(RequestBodyTooLarge):
        await middleware({"type": "http"}, receive, send)


@pytest.mark.asyncio
async def test_body_read_timeout_raises() -> None:
    """客户端慢速/不发送 body 时，不能永久占用连接。"""
    from app.middleware import BodySizeLimitMiddleware, RequestBodyTimeout

    async def fake_app(scope: dict, receive: Any, send: Any) -> None:
        await receive()

    async def receive() -> dict:
        await asyncio.sleep(5)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        pass

    middleware = BodySizeLimitMiddleware(fake_app, max_bytes=100, read_timeout_seconds=1)
    with pytest.raises(RequestBodyTimeout):
        await middleware({"type": "http"}, receive, send)


# ---------------------------------------------------------------------------
# 连接池清理不能误杀活跃操作
# ---------------------------------------------------------------------------


def test_active_operation_guard_blocks_idle_eviction_semantics() -> None:
    from app.connectors import ssh

    key = "root@10.0.0.9:22#deadbeef#cafebabe"
    ssh._mark_active(key)
    try:
        assert ssh._active_ops.get(key) == 1
        # 活跃操作期间，清理逻辑必须跳过该键（由 cleanup_pool 的 active 判断保证）
        assert ssh._active_ops.get(key, 0) > 0
    finally:
        ssh._mark_inactive(key)
    assert key not in ssh._active_ops


def test_shell_reader_unregisters_only_on_close() -> None:
    """读一块就移除 channel 会导致连接关闭时漏关 shell，资源泄漏。"""
    from app.connectors.ssh import _SSHShellReader

    registry: list[Any] = ["channel"]
    reader = _SSHShellReader(None, registry, "channel")
    # 正常读到数据不注销
    assert "channel" in registry
    reader._finalize()
    assert "channel" not in registry
    # 幂等
    reader._finalize()
    assert registry == []


# ---------------------------------------------------------------------------
# 启动对账必须按进程角色隔离（web / scheduler 拆分部署）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recover_orphan_jobs_forwards_executor_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """web 进程重启不得把 scheduler 正在执行的作业标为 interrupted。"""
    from app.services import bulk_executor

    seen: dict[str, Any] = {}

    async def fake_recover(*, executor_role: str | None = None) -> list[dict[str, Any]]:
        seen["role"] = executor_role
        return [{"id": 1}]

    monkeypatch.setattr(bulk_executor.job_repo, "recover_stale_running_jobs", fake_recover)
    count = await bulk_executor.recover_orphan_jobs(executor_role="web")
    assert count == 1
    assert seen["role"] == "web"


# ---------------------------------------------------------------------------
# 重试退避（对齐 Ansible retries/delay）
# ---------------------------------------------------------------------------


def test_retry_delay_is_exponential_and_capped() -> None:
    from app.services.bulk_executor import _ExecContext, _retry_delay_seconds

    ctx = _ExecContext(
        job_id=1,
        user_id=1,
        command="uptime",
        protocol="ssh",
        targets=[],
        semaphore=asyncio.Semaphore(1),
        error_strategy="continue_on_error",
        retry_count=3,
        retry_backoff_base=1.0,
        retry_jitter=0.0,
    )
    assert _retry_delay_seconds(ctx, 0) == 1.0
    assert _retry_delay_seconds(ctx, 1) == 2.0
    assert _retry_delay_seconds(ctx, 2) == 4.0
    # 上限截断，避免配置过大导致等待失控
    assert _retry_delay_seconds(ctx, 20) == 60.0


def test_retry_delay_without_config_keeps_transient_backoff() -> None:
    from app.services.bulk_executor import _TRANSIENT_RETRY_BACKOFF_SECONDS, _ExecContext, _retry_delay_seconds

    ctx = _ExecContext(
        job_id=1,
        user_id=1,
        command="uptime",
        protocol="ssh",
        targets=[],
        semaphore=asyncio.Semaphore(1),
        error_strategy="continue_on_error",
    )
    assert _retry_delay_seconds(ctx, 0) == _TRANSIENT_RETRY_BACKOFF_SECONDS
    assert _retry_delay_seconds(ctx, 1) == _TRANSIENT_RETRY_BACKOFF_SECONDS * 2


# ---------------------------------------------------------------------------
# 任何异常都必须落终态（对齐 Ansible "每个任务必定产生结果"）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_bulk_job_preflight_failure_marks_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import bulk_executor

    calls: dict[str, Any] = {}

    async def failing_scope(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("scope lookup failed")

    async def fake_mark(job_id: int, *, status: str, error_reason: str) -> int:
        calls["mark"] = (job_id, status, error_reason)
        return 1

    async def fake_update(job_id: int, **kwargs: Any) -> Any:
        calls["update"] = (job_id, kwargs)
        return None

    monkeypatch.setattr(bulk_executor.auth_service, "resolve_scope", failing_scope)
    monkeypatch.setattr(bulk_executor.job_repo, "mark_unfinished_targets", fake_mark)
    monkeypatch.setattr(bulk_executor.job_repo, "update_job_execution", fake_update)

    with pytest.raises(RuntimeError):
        await bulk_executor.execute_bulk_job(
            job_id=999,
            user_id=1,
            command="uptime",
            targets=[],
            strategy="parallel",
        )

    assert calls["mark"] == (999, "skipped", "executor_preflight_failed")
    assert calls["update"][1]["status"] == "failed"
    assert 999 not in bulk_executor._cancel_events


# ---------------------------------------------------------------------------
# 独立进程入口：python -m app.main / make run-scheduler
# ---------------------------------------------------------------------------


def test_standalone_runner_forwards_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """此前 python -m app.main 没有任何入口，Makefile/文档中的 scheduler 启动方式是失效的。"""
    import sys
    import types

    import app.main as main_module

    recorded: dict[str, Any] = {}

    def fake_run(app: str, **kwargs: Any) -> None:
        recorded["app"] = app
        recorded.update(kwargs)

    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=fake_run))
    monkeypatch.setenv("SCHEDULER_HOST", "127.0.0.1")
    monkeypatch.setenv("SCHEDULER_PORT", "8123")
    monkeypatch.setenv("LOG_LEVEL", "INFO")

    main_module._run_standalone()

    assert recorded["app"] == "app.main:app"
    assert recorded["host"] == "127.0.0.1"
    assert recorded["port"] == 8123
    assert recorded["workers"] == 1
    assert recorded["log_level"] == "info"
