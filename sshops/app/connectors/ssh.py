"""SSH Connector —— AsyncSSH 实现。

关键设计：
- **Host key 严格校验（失败关闭）**：
  - 配置 `SSH_KNOWN_HOSTS` → 读取该 known_hosts 文件；
  - 未配置 → 使用 AsyncSSH 默认 known_hosts，未知主机将被拒绝；
  - 资产 `host_key=""` → 仅当 `ALLOW_INSECURE_HOST_KEY=true` 时允许跳过（测试用，生产禁止）；
  - 资产 `host_key=<fingerprint>` → 连接后二次比对指纹。
- **目标级 asyncio.Lock**：同一 host:port 不允许多个并发连接同时握手（减少 banner 风暴）。
  但连接成功后会释放，允许多个独立 channel 复用同一 SSH 连接。
- **连接池**：每个 `username@host:port` 维护一个 SSHClient 单例，后续 exec/PTY 从同一会话开 channel。
  连接池有 TTL（默认 30 分钟），空闲超时自动关闭。
- **私钥/密码双通道**：凭据层解包后，优先尝试私钥（若有），fallback 密码。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import asyncssh

from ..config import get_settings
from .base import (
    AuthenticationError,
    BaseConnector,
    ConnectionError,
    ConnectionParams,
    ConnectionStatus,
    ExecResult,
    HostKeyMismatchError,
)

logger = logging.getLogger("sshops.connectors.ssh")


# ===================================================================
# 目标级锁 + 连接池
# ===================================================================

# 每个目标一个 asyncio.Lock，防止并发握手风暴
_target_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

# 连接池：key → (client, last_used_at_monotonic)
_pool: dict[str, tuple[asyncssh.SSHClientConnection, float]] = {}

# 每个池键的活跃操作计数（exec / PTY shell）。清理任务不得关闭仍有操作的连接，
# 否则长命令或交互终端会被"空闲回收"误杀。
_active_ops: dict[str, int] = defaultdict(int)

# 后台清理任务引用（防止被 GC）
_pool_cleanup_task: asyncio.Task[Any] | None = None
# 缺失 known_hosts 只告警一次，避免每次握手刷屏
_known_hosts_warned = False


def _mark_active(key: str) -> None:
    _active_ops[key] += 1


def _mark_inactive(key: str) -> None:
    current = _active_ops.get(key, 0)
    if current <= 1:
        _active_ops.pop(key, None)
    else:
        _active_ops[key] = current - 1


def _touch(key: str) -> None:
    entry = _pool.get(key)
    if entry is not None:
        _pool[key] = (entry[0], time.monotonic())


def _evict(key: str) -> None:
    client, _ = _pool.pop(key, (None, 0.0))
    if client is not None and not client.is_closed():
        with contextlib.suppress(Exception):
            client.close()
    # 仅在没有活跃操作、且锁未被占用时清理锁表，防止无界增长
    lock = _target_locks.get(key)
    if lock is not None and not lock.locked() and _active_ops.get(key, 0) == 0:
        _target_locks.pop(key, None)


async def cleanup_pool() -> None:
    """周期性清理过期/超量连接。只回收空闲连接，绝不关闭活跃操作中的连接。"""
    while True:
        await asyncio.sleep(60)
        settings = get_settings()
        # 空闲阈值至少大于单条命令超时，避免暂停中的长命令连接被回收
        ttl = float(max(settings.ssh_idle_eviction_seconds, settings.ssh_command_timeout_seconds + 60))
        now = time.monotonic()

        stale: list[tuple[str, float]] = []
        for key, (client, ts) in list(_pool.items()):
            idle = now - ts
            if _active_ops.get(key, 0) > 0:
                continue
            if client.is_closed() or idle > ttl:
                stale.append((key, idle))
        for key, idle in stale:
            _evict(key)
            logger.info("SSH pool evicted: %s (idle=%.0fs)", key, idle)

        # 超量保护：只回收空闲连接中最久未使用的，活跃连接不参与
        max_conn = max(1, settings.ssh_pool_max_connections)
        if len(_pool) > max_conn:
            overflow = len(_pool) - max_conn
            idle_entries = sorted(
                ((key, ts) for key, (_, ts) in _pool.items() if _active_ops.get(key, 0) == 0),
                key=lambda item: item[1],
            )
            evictable = idle_entries[:overflow]
            for key, _ in evictable:
                _evict(key)
                # 超限属于容量异常，用 WARNING 让运维能在日志中定位（此前是 INFO）
                logger.warning(
                    "SSH pool over limit: evicted idle connection %s (size=%d, max=%d)",
                    key,
                    len(_pool),
                    max_conn,
                )
            if len(evictable) < overflow:
                # 活跃连接不能强杀；保留告警，指标端点可看到持续超限
                logger.warning(
                    "SSH pool over limit with %d active connection(s) not evictable (size=%d, max=%d)",
                    overflow - len(evictable),
                    len(_pool),
                    max_conn,
                )

        # 目标锁表清理：握手失败且从未进入连接池的目标会残留 asyncio.Lock。
        # 长期扫描大量不可达主机时，不清理会导致内存无界增长（对齐 Ansible 无主机级残留状态）。
        for lock_key in list(_target_locks.keys()):
            if lock_key in _pool or _active_ops.get(lock_key, 0) > 0:
                continue
            lock_obj = _target_locks.get(lock_key)
            if lock_obj is not None and not lock_obj.locked():
                _target_locks.pop(lock_key, None)


def ensure_pool_cleanup_started() -> None:
    """在事件循环中启动清理任务（幂等）。"""
    global _pool_cleanup_task
    loop = asyncio.get_running_loop()
    if _pool_cleanup_task is None or _pool_cleanup_task.done():
        _pool_cleanup_task = loop.create_task(cleanup_pool())


def get_pool_stats() -> dict[str, int]:
    """SSH 连接池只读指标（供 /api/ops/metrics 使用）。"""
    return {
        "entries": len(_pool),
        "max_entries": max(1, get_settings().ssh_pool_max_connections),
        "active_entries": sum(1 for key in _pool if _active_ops.get(key, 0) > 0),
        "active_operations": sum(_active_ops.values()),
        "target_locks": len(_target_locks),
    }


async def get_or_create_client(params: ConnectionParams) -> asyncssh.SSHClientConnection:
    """获取（或创建）目标 SSH 连接。带目标级锁。"""
    key = params.key
    lock = _target_locks[key]

    # 第一次检查（无锁）
    if key in _pool and not _pool[key][0].is_closed():
        client, _ = _pool[key]
        _pool[key] = (client, time.monotonic())
        return client

    acquired = False
    try:
        async with lock:
            # 锁内二次检查
            if key in _pool and not _pool[key][0].is_closed():
                client, _ = _pool[key]
                _pool[key] = (client, time.monotonic())
                acquired = True
                return client

            client = await _establish_ssh_client(params)
            _pool[key] = (client, time.monotonic())
            ensure_pool_cleanup_started()
            acquired = True
            return client
    finally:
        # 握手失败/取消：清理这个目标锁，避免"大量不可达目标"把锁表撑大。
        # 仅在锁已释放、无活跃操作、且未进入连接池时删除，防止并发误删正在使用的锁。
        if not acquired and not lock.locked() and key not in _pool and _active_ops.get(key, 0) == 0:
            _target_locks.pop(key, None)


async def close_pool_entry(key: str) -> None:
    """显式移除池条目（连接异常时调用）。"""
    _evict(key)


# ===================================================================
# 低层 SSH 连接建立
# ===================================================================


async def _establish_ssh_client(params: ConnectionParams) -> asyncssh.SSHClientConnection:
    """真正的 SSH 握手。host key 严格校验。"""
    settings = get_settings()

    # --- host key 处理（默认失败关闭）---
    known_hosts_path = settings.ssh_known_hosts
    known_hosts_file = known_hosts_path if known_hosts_path and Path(known_hosts_path).is_file() else None
    global _known_hosts_warned
    if known_hosts_path and known_hosts_file is None and not _known_hosts_warned:
        # 配置了路径但文件不存在：不静默降级，明确提示运维（仍由 AsyncSSH 默认校验兜底）
        # 只告警一次，避免每次连接握手刷屏
        _known_hosts_warned = True
        logger.warning(
            "SSH_KNOWN_HOSTS is configured but not a readable file: %s — falling back to AsyncSSH default known_hosts",
            known_hosts_path,
        )

    connect_kwargs: dict[str, Any] = {}
    if params.host_key == "":
        # 空字符串 = 显式测试模式；必须通过环境变量二次确认，生产默认拒绝
        if not settings.allow_insecure_host_key:
            raise HostKeyMismatchError(
                f"SSH host key verification is required for {params.host}:{params.port}. "
                "Set SSH_KNOWN_HOSTS or provide a host key fingerprint."
            )
        logger.warning("SSH host key check DISABLED for %s (EXPLICIT TEST MODE)", params.key)
        connect_kwargs["known_hosts"] = None
    elif known_hosts_file is not None:
        connect_kwargs["known_hosts"] = known_hosts_file
    # 未配置且非测试模式：交给 AsyncSSH 默认 known_hosts（未知主机将被拒绝）

    # --- 认证 ---
    client_keys: list[Any] | None = None
    password: str | None = params.password

    if params.private_key:
        # 直接在内存中导入私钥，避免明文私钥落盘
        try:
            loaded_key = asyncssh.import_private_key(params.private_key, params.passphrase)
        except (asyncssh.KeyImportError, ValueError) as exc:
            raise AuthenticationError(f"SSH private key import failed for {params.key}") from exc
        client_keys = [loaded_key]

    try:
        client = await asyncssh.connect(
            host=params.host,
            port=params.port,
            username=params.username,
            password=password,
            client_keys=client_keys,
            passphrase=params.passphrase,
            connect_timeout=params.timeout,
            keepalive_interval=30,
            keepalive_count_max=3,
            preferred_auth=["publickey", "password"],
            agent_path=None,  # 不依赖 ssh-agent
            **connect_kwargs,
        )
    except asyncssh.HostKeyNotVerifiable as exc:
        raise HostKeyMismatchError(
            f"SSH host key verification failed for {params.host}:{params.port}. "
            f"Add host key to known_hosts or provide explicit fingerprint."
        ) from exc
    except asyncssh.PermissionDenied as exc:
        raise AuthenticationError(f"SSH auth failed for {params.key}") from exc
    except asyncssh.TimeoutError as exc:
        raise ConnectionError(f"SSH timeout connecting to {params.host}:{params.port}") from exc
    except asyncssh.ProcessError as exc:
        raise ConnectionError(f"SSH process error: {exc}") from exc
    except OSError as exc:
        raise ConnectionError(f"SSH socket error: {exc}") from exc

    # 如果 params.host_key 是指纹字符串，做二次校验
    if params.host_key and params.host_key != "":
        try:
            key = client.get_server_host_key()
            actual_fp = key.get_fingerprint()  # type: ignore[attr-defined]
            expected = params.host_key.lower().replace(":", "")
            actual_clean = actual_fp.lower().replace(":", "").replace("sha256:", "")
            if expected != actual_clean:
                client.close()
                raise HostKeyMismatchError(
                    f"SSH host key fingerprint mismatch for {params.host}. "
                    f"Expected: {params.host_key}, got: {actual_fp}"
                )
        except HostKeyMismatchError:
            raise
        except Exception as exc:
            logger.warning("SSH fingerprint verification secondary check failed for %s: %s", params.key, exc)

    logger.info("SSH connected: %s (cipher=%s)", params.key, client.get_extra_info("cipher"))
    return client


# ===================================================================
# SSH Connector 主类
# ===================================================================


async def _read_capped(stream: Any, output_limit: int) -> tuple[bytes, bool]:
    """并发读取输出流。超过 output_limit 的部分丢弃（继续排空防止对端阻塞）。

    返回 (内容, 是否被截断)。stdout/stderr 必须并发读取，
    顺序读会在其中一路写满管道时死锁。跨上限的块只保留到上限为止。
    """
    limit = max(1, output_limit)
    chunks: list[bytes] = []
    kept = 0
    truncated = False
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        if kept < limit:
            take = chunk[: limit - kept]
            chunks.append(take)
            kept += len(take)
            if len(take) < len(chunk):
                truncated = True
        else:
            truncated = True
    return b"".join(chunks), truncated


class SSHConnector(BaseConnector):
    """AsyncSSH 实现。使用连接池复用 client。"""

    def __init__(self, params: ConnectionParams) -> None:
        super().__init__(params)
        self._client: asyncssh.SSHClientConnection | None = None
        self._active_shells: list[asyncssh.SSHClientProcess] = []

    # --- 生命周期 ---

    async def connect(self) -> None:
        self.status = ConnectionStatus.CONNECTING
        try:
            self._client = await get_or_create_client(self.params)
            self.status = ConnectionStatus.CONNECTED
        except Exception:
            self.status = ConnectionStatus.FAILED
            raise

    async def close(self) -> None:
        # 关闭所有 open shell（channel 对象，直接关闭）
        for channel in self._active_shells:
            with contextlib.suppress(Exception):
                channel.close()
        self._active_shells.clear()

        # 不立即销毁池连接——留待下次复用。但标记自己为关闭状态
        self._client = None
        self.status = ConnectionStatus.CLOSED

    async def is_alive(self) -> bool:
        if self._client is None or self._client.is_closed():
            return False
        try:
            # AsyncSSH 没有直接 ping，但可以检查 get_extra_info("peername")
            return self._client.get_extra_info("peername") is not None
        except Exception:
            return False

    # --- exec ---

    async def exec(
        self,
        command: str,
        *,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        settings = get_settings()
        client = self._client or await get_or_create_client(self.params)
        self._client = client

        start = time.perf_counter()
        # 命令超时：优先调用方指定，否则用全局 SSH_COMMAND_TIMEOUT（此前误用连接超时+30s）
        time_limit = float(timeout if timeout is not None else settings.ssh_command_timeout_seconds)
        output_limit = settings.ssh_exec_output_limit_bytes
        deadline = start + time_limit
        proc: asyncssh.SSHClientProcess[bytes] | None = None
        out_task: asyncio.Task[tuple[bytes, bool]] | None = None
        err_task: asyncio.Task[tuple[bytes, bool]] | None = None

        # 活跃操作计数：连接池清理不得回收正在执行命令的连接
        _mark_active(self.params.key)
        try:
            proc = await asyncio.wait_for(
                client.create_process(
                    command,
                    env=env,
                    encoding=None,
                ),
                timeout=max(0.1, deadline - time.perf_counter()),
            )
            out_task = asyncio.create_task(_read_capped(proc.stdout, output_limit))
            err_task = asyncio.create_task(_read_capped(proc.stderr, output_limit))
            # 读取同样受命令时限约束：远端进程退出但流未关闭（半开/异常）时，
            # 无超时的 gather 会永久挂起，占住连接与协程。
            (stdout_b, out_trunc), (stderr_b, err_trunc) = await asyncio.wait_for(
                asyncio.gather(out_task, err_task),
                timeout=max(0.1, deadline - time.perf_counter()),
            )
            await asyncio.wait_for(proc.wait(), timeout=max(0.1, deadline - time.perf_counter()))
            exit_code = proc.exit_status if proc.exit_status is not None else -1
            stdout = stdout_b.decode("utf-8", errors="replace")
            stderr = stderr_b.decode("utf-8", errors="replace")
            # 截断说明写入 stderr 尾部，让调用方能感知结果不完整
            if out_trunc:
                stderr += f"\n[sshops] stdout 超过 {output_limit} 字节上限，已截断"
            if err_trunc:
                stderr += f"\n[sshops] stderr 超过 {output_limit} 字节上限，已截断"
        except TimeoutError:
            # 超时必须终止远端进程，否则命令会在目标主机继续运行
            if proc is not None:
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            # 只有当前连接没有其他活跃操作时才回收，避免误杀共享同一 client 的终端会话
            if _active_ops.get(self.params.key, 0) <= 1:
                await close_pool_entry(self.params.key)
                self._client = None
                self.status = ConnectionStatus.FAILED
            raise ConnectionError(f"SSH exec timeout ({time_limit}s)") from None
        except Exception as exc:
            # 连接级异常后强制淘汰池条目：半开连接不会被 is_closed() 发现，
            # 不淘汰会导致重试继续复用坏连接
            if _active_ops.get(self.params.key, 0) <= 1:
                await close_pool_entry(self.params.key)
                self._client = None
                self.status = ConnectionStatus.FAILED
            raise ConnectionError(f"SSH exec failed: {exc}") from exc
        finally:
            # 无论成功/超时/异常，都不能遗留读流任务（否则协程泄漏并可能继续占用内存）
            for task in (out_task, err_task):
                if task is not None and not task.done():
                    task.cancel()
            if out_task is not None or err_task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.gather(*[t for t in (out_task, err_task) if t is not None], return_exceptions=True)
            _mark_inactive(self.params.key)
            _touch(self.params.key)

        duration_ms = (time.perf_counter() - start) * 1000

        return ExecResult(
            stdout=stdout,
            stderr=stderr,
            exit_code=exit_code,
            duration_ms=duration_ms,
        )

    # --- 交互式 PTY shell ---

    async def open_shell(
        self,
        *,
        width: int = 80,
        height: int = 24,
    ) -> tuple[Any, Any]:
        """打开 PTY shell，返回 (reader async iterator, writer callable)。

        reader: async for chunk in reader: chunk 是 bytes
        writer: await writer(data_bytes: bytes)
        """
        client = self._client or await get_or_create_client(self.params)
        self._client = client

        # asyncssh 2.x 的 create_session 需要 session_factory 参数；
        # 交互式 PTY shell 应使用 create_process(None, ...)，它返回带 stdin/stdout 的进程对象。
        _mark_active(self.params.key)
        try:
            process = await client.create_process(
                None,
                term_type="xterm-256color",
                term_size=(width, height),
                encoding=None,
            )
        except Exception:
            _mark_inactive(self.params.key)
            raise

        self._active_shells.append(process)
        self._current_channel = process

        reader = _SSHShellReader(
            process.stdout,
            self._active_shells,
            process,
            on_close=lambda: _mark_inactive(self.params.key),
        )
        writer = _SSHShellWriter(process.stdin)
        return reader, writer

    async def resize(self, width: int, height: int) -> None:
        """调整 PTY 窗口大小（xterm resize 事件）。"""
        channel = getattr(self, "_current_channel", None)
        if channel is not None:
            channel.change_terminal_size(width, height)

    async def open_sftp(self) -> Any:
        """打开 SFTP 客户端，复用同一 SSH 连接。"""
        client = self._client or await get_or_create_client(self.params)
        self._client = client
        try:
            return await client.start_sftp_client()
        except (asyncssh.Error, OSError) as exc:
            raise ConnectionError(f"Failed to open SFTP session: {exc}") from exc


class _SSHShellReader:
    """SSH PTY stdout 流迭代器。"""

    def __init__(self, stdout: Any, registry: list, channel: Any, on_close: Any = None) -> None:
        self._stdout = stdout
        self._registry = registry
        self._channel = channel
        self._on_close = on_close
        self._closed = False

    def __aiter__(self) -> _SSHShellReader:
        return self

    def _finalize(self) -> None:
        """只在流真正结束时执行一次（此前每读一块就移除 channel，导致 close 无法关闭）。"""
        if self._closed:
            return
        self._closed = True
        if self._channel in self._registry:
            self._registry.remove(self._channel)
        if self._on_close is not None:
            with contextlib.suppress(Exception):
                self._on_close()

    async def __anext__(self) -> bytes:
        try:
            chunk = await self._stdout.read(4096)
        except asyncio.CancelledError:
            self._finalize()
            raise
        except Exception:
            self._finalize()
            raise StopAsyncIteration from None
        if not chunk:
            self._finalize()
            raise StopAsyncIteration
        return chunk


class _SSHShellWriter:
    """SSH PTY stdin 写入器。"""

    def __init__(self, stdin: Any) -> None:
        self._stdin = stdin

    async def write(self, data: bytes) -> None:
        try:
            self._stdin.write(data)
            await self._stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def __call__(self, data: bytes) -> Any:
        return self.write(data)
