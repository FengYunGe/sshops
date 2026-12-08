"""Connector 抽象基类 —— SSH/Telnet 统一接口。

约束：
- 子类只负责协议层：建立连接、执行命令、传输 PTY 流、关闭连接。
- 绝不读写业务数据库、不做权限校验、不记录审计日志（由 Service 层负责）。
- 通过 __aenter__/__aexit__ 支持 async with 上下文管理。
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class ConnectionStatus(StrEnum):
    """连接状态枚举。"""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"
    CLOSED = "closed"


@dataclass
class ConnectionParams:
    """统一的连接参数。子类据此决定协议层配置。"""

    host: str
    port: int
    username: str
    password: str | None = None
    private_key: str | None = None
    passphrase: str | None = None
    timeout: float = 10.0
    # host_key 是 SSH host key 指纹或 known_hosts 字符串。
    # None 表示严格模式（必须提供已知 host key 或系统 known_hosts）。
    # 空字符串 "" 表示跳过校验（测试用，生产禁止）。
    host_key: str | None = None
    # 是否允许协议降级（Telnet 降级前必须显式为 True）
    allow_telnet: bool = False
    # 资产 ID（用于日志/锁上下文）
    asset_id: int | None = None
    # 目标唯一键（host:port + username）
    key: str = ""

    def __post_init__(self) -> None:
        if not self.key:
            self.key = f"{self.username}@{self.host}:{self.port}"


@dataclass
class ExecResult:
    """exec 命令执行结果。"""

    stdout: str
    stderr: str
    exit_code: int
    duration_ms: float


class ConnectionError(Exception):
    """连接失败基类。"""


class HostKeyMismatchError(ConnectionError):
    """SSH host key 校验失败。"""


class ProtocolNegotiationError(ConnectionError):
    """Telnet IAC 协商失败。"""


class AuthenticationError(ConnectionError):
    """认证失败。"""


# ---------------------------------------------------------------------------
# 抽象基类
# ---------------------------------------------------------------------------


class BaseConnector(abc.ABC):
    """SSH/Telnet 统一协议接口。"""

    def __init__(self, params: ConnectionParams) -> None:
        self.params = params
        self.status: ConnectionStatus = ConnectionStatus.DISCONNECTED

    # --- 上下文管理 ---

    async def __aenter__(self) -> BaseConnector:
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    # --- 核心方法（子类实现）---

    @abc.abstractmethod
    async def connect(self) -> None:
        """建立连接。失败抛 ConnectionError 子类。"""

    @abc.abstractmethod
    async def close(self) -> None:
        """关闭连接（幂等，已关闭时静默返回）。"""

    @abc.abstractmethod
    async def exec(
        self,
        command: str,
        *,
        timeout: float | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        """执行单条命令，返回 stdout/stderr/exit_code。"""

    @abc.abstractmethod
    async def open_shell(
        self,
        *,
        width: int = 80,
        height: int = 24,
    ) -> tuple[AsyncIterator[bytes], callable]:
        """打开交互式 PTY shell。

        返回 (输出流迭代器, 输入写入函数):
        - 输出流: async for chunk in reader: ... 读取 stdout/stderr 混合流
        - 输入写入: await writer(data_bytes) 发送按键/命令
        """

    @abc.abstractmethod
    async def is_alive(self) -> bool:
        """轻量探活。"""

    async def resize(self, width: int, height: int) -> None:
        """调整终端窗口大小。默认无操作，由支持 PTY 的协议覆盖。"""
        return None

    async def open_sftp(self) -> Any:
        """打开 SFTP 客户端（仅 SSH 支持）。"""
        raise ConnectionError("SFTP is only supported over SSH")
