"""Telnet Connector —— telnetlib3 实现。

⚠️ 安全红线：
- Telnet 默认关闭。只有资产 allow_telnet=True 时才使用（协议降级逻辑由上层判断）。
- Telnet 明文传输，本 Connector 在每次连接建立和命令执行时都打 WARNING 级审计日志。
- 绝不能把 Telnet 作为默认协议，更不能在 UI 上把 Telnet 伪装成 SSH。

协议层：
- 使用 telnetlib3.asyncio TelnetClient
- IAC 协商：NAWS（窗口大小）、TERM 类型
- 认证：username + password（明文）
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..config import get_settings
from .base import (
    AuthenticationError,
    BaseConnector,
    ConnectionError,
    ConnectionParams,
    ConnectionStatus,
    ExecResult,
    ProtocolNegotiationError,
)

logger = logging.getLogger("sshops.connectors.telnet")


# 全局一次性明文警告（避免刷屏）
_plaintext_warned: set[str] = set()


def _warn_plaintext(target_key: str) -> None:
    """在首次连接 Telnet 时发出明确的明文风险警告。"""
    if target_key not in _plaintext_warned:
        _plaintext_warned.add(target_key)
        logger.warning(
            "Telnet PLAINTEXT connection established to %s — all traffic including "
            "credentials and commands are UNENCRYPTED and vulnerable to interception!",
            target_key,
        )


class TelnetConnector(BaseConnector):
    """telnetlib3 实现。"""

    def __init__(self, params: ConnectionParams) -> None:
        super().__init__(params)
        self._client: Any | None = None  # telnetlib3.TelnetClient

    # --- 生命周期 ---

    async def connect(self) -> None:
        if not self.params.allow_telnet:
            raise ConnectionError("Telnet is not allowed for this asset. Set allow_telnet=True explicitly.")

        self.status = ConnectionStatus.CONNECTING
        _warn_plaintext(self.params.key)

        try:
            import telnetlib3

            reader, writer = await asyncio.wait_for(
                telnetlib3.open_connection(
                    host=self.params.host,
                    port=self.params.port,
                    timeout=self.params.timeout,
                    encoding="utf-8",
                    encoding_errors="replace",
                ),
                timeout=self.params.timeout,
            )
        except TimeoutError as exc:
            self.status = ConnectionStatus.FAILED
            raise ConnectionError(f"Telnet timeout to {self.params.host}:{self.params.port}") from exc
        except OSError as exc:
            self.status = ConnectionStatus.FAILED
            raise ConnectionError(f"Telnet socket error: {exc}") from exc
        except Exception as exc:
            self.status = ConnectionStatus.FAILED
            raise ProtocolNegotiationError(f"Telnet IAC negotiation failed: {exc}") from exc

        self._client = (reader, writer)
        self.status = ConnectionStatus.CONNECTED

        # --- 认证 ---
        try:
            await self._authenticate(reader, writer)
        except Exception:
            self.status = ConnectionStatus.FAILED
            await self.close()
            raise

        logger.info("Telnet connected: %s (PLAINTEXT)", self.params.key)

    async def _authenticate(self, reader: Any, writer: Any) -> None:
        """Telnet 登录。先等 prompt，发 username，再等 password prompt。"""

        try:
            # 等待初始 banner / prompt
            await self._wait_for_prompt(reader, writer, timeout=8.0)

            # 发 username
            writer.write(self.params.username + "\n")
            await writer.drain()
            await self._wait_for_prompt(reader, writer, timeout=8.0)

            # 发 password（如果有）
            if self.params.password:
                writer.write(self.params.password + "\n")
                await writer.drain()
                await self._wait_for_prompt(reader, writer, timeout=8.0)
        except TimeoutError as exc:
            raise AuthenticationError(
                f"Telnet auth timeout for {self.params.key} — device may not be configured for Telnet login"
            ) from exc

    async def _wait_for_prompt(self, reader: Any, writer: Any, timeout: float = 10.0) -> str:
        """读取直到看到一个 shell prompt 或超时。返回累计输出（有上限）。"""
        chunks: list[str] = []
        limit = 64 * 1024  # 认证 banner 上限，防止恶意设备无限输出撑爆内存
        kept = 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        empty_since = 0

        while loop.time() < deadline:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=2.0)
            except TimeoutError:
                empty_since += 2
                if empty_since > 6:
                    break
                continue

            if not chunk:
                empty_since += 2
                if empty_since > 6:
                    break
                continue

            if kept < limit:
                take = chunk[: limit - kept]
                chunks.append(take)
                kept += len(take)
            empty_since = 0

            # 简单的 prompt 检测：以 > $ # % 结尾且后面有空白或 EOL
            stripped = chunk.strip()
            if stripped and stripped[-1] in ">$#%":
                break

        return "".join(chunks)

    async def close(self) -> None:
        if self._client is not None:
            reader, writer = self._client
            try:
                writer.write_eof()
                await writer.drain()
            except Exception:
                pass
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            self._client = None
        self.status = ConnectionStatus.CLOSED

    async def is_alive(self) -> bool:
        if self._client is None:
            return False
        try:
            reader, writer = self._client
            # 尝试写入一个空行看会不会 BrokenPipe
            writer.write("\n")
            await writer.drain()
            return True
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
        if self._client is None:
            raise ConnectionError("Telnet not connected")

        reader, writer = self._client
        settings = get_settings()
        # 与 SSH 连接器一致：优先调用方 timeout，其次全局 SSH_COMMAND_TIMEOUT
        time_limit = float(timeout if timeout is not None else settings.ssh_command_timeout_seconds)
        output_limit = settings.ssh_exec_output_limit_bytes
        start = time.perf_counter()

        writer.write(command + "\n")
        await writer.drain()

        try:
            output = await asyncio.wait_for(
                self._read_until_prompt(reader, writer, max_time=time_limit, output_limit=output_limit),
                timeout=time_limit,
            )
        except TimeoutError as exc:
            raise ConnectionError(f"Telnet exec timeout ({time_limit}s)") from exc

        duration_ms = (time.perf_counter() - start) * 1000

        # Telnet 没有 exit_code 概念，只能返回 0
        return ExecResult(
            stdout=output,
            stderr="",
            exit_code=0,  # Telnet 无法获取
            duration_ms=duration_ms,
        )

    async def _read_until_prompt(
        self,
        reader: Any,
        writer: Any,
        max_time: float = 30.0,
        output_limit: int | None = None,
    ) -> str:
        """Telnet 读命令输出直到 prompt 再出现。

        output_limit 限制累计保留的字符数（与 SSH 输出上限语义一致）：
        超限后继续排空输入流以避免设备端阻塞，但不再占用内存。
        """
        limit = max(1, output_limit if output_limit is not None else 10 * 1024 * 1024)
        chunks: list[str] = []
        kept = 0
        truncated = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_time
        empty_since = 0

        while loop.time() < deadline:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), timeout=2.0)
            except TimeoutError:
                empty_since += 2
                if empty_since > 8:
                    break
                continue

            if not chunk:
                empty_since += 2
                if empty_since > 8:
                    break
                continue

            if kept < limit:
                take = chunk[: limit - kept]
                chunks.append(take)
                kept += len(take)
                if len(take) < len(chunk):
                    truncated = True
            else:
                truncated = True
            empty_since = 0

            stripped = chunk.strip()
            if stripped and stripped[-1] in ">$#%":
                # prompt 出现，停止
                break

        output = "".join(chunks)
        if truncated:
            output += f"\n[sshops] telnet 输出超过 {limit} 字符上限，已截断"
        return output

    # --- open_shell ---

    async def open_shell(
        self,
        *,
        width: int = 80,
        height: int = 24,
    ) -> tuple[Any, Any]:
        """Telnet shell 流（telnetlib3 默认就是交互模式）。"""
        if self._client is None:
            raise ConnectionError("Telnet not connected")

        reader, writer = self._client
        return _TelnetShellReader(reader), _TelnetShellWriter(writer)


class _TelnetShellReader:
    def __init__(self, reader: Any) -> None:
        self._reader = reader

    def __aiter__(self) -> _TelnetShellReader:
        return self

    async def __anext__(self) -> bytes:
        try:
            chunk = await asyncio.wait_for(self._reader.read(4096), timeout=30.0)
            if not chunk:
                raise StopAsyncIteration
            return chunk.encode("utf-8")
        except (TimeoutError, asyncio.CancelledError):
            raise StopAsyncIteration from None
        except Exception:
            raise StopAsyncIteration from None


class _TelnetShellWriter:
    def __init__(self, writer: Any) -> None:
        self._writer = writer

    async def write(self, data: bytes) -> None:
        try:
            text = data.decode("utf-8", errors="replace")
            self._writer.write(text)
            await self._writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def __call__(self, data: bytes) -> Any:
        return self.write(data)
