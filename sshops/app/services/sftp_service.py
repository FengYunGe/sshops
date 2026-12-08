"""SFTP Service —— 远程文件浏览/上传/下载/删除。

安全规则：
- 只接受绝对路径；拒绝任何包含 `..` 的路径段（防路径穿越）
- 每次操作做资产级 RBAC 校验（terminal 权限 = 资产访问权）
- 下载 ≤ 20MB，上传 ≤ 10MB
- 每个操作写审计（含路径、字节数）
- Telnet 资产不支持 SFTP（仅 SSH）
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import posixpath
import stat
from typing import Any

from ..config import get_settings
from ..connectors import SSHConnector, build_connector_for_asset
from ..exceptions import ConnectionException, ErrorCode, InvalidArgumentException, PermissionDeniedException
from ..repositories import assets as asset_repo
from ..repositories import audit_logs as audit_repo
from . import auth as auth_service
from .credential_management import get_credential_for_connector

logger = logging.getLogger("sshops.services.sftp")


def max_upload_bytes() -> int:
    """单文件上传上限（字节），由 SFTP_MAX_UPLOAD_BYTES 配置。"""
    return max(1, get_settings().sftp_max_upload_bytes)


def max_download_bytes() -> int:
    """单文件下载上限（字节），由 SFTP_MAX_DOWNLOAD_BYTES 配置。"""
    return max(1, get_settings().sftp_max_download_bytes)


# 单个 SFTP 远端操作的超时（秒）。远端卡死时请求必须能返回明确错误，
# 而不是让 HTTP 连接一直挂着。删除目录这类可能较慢的操作放宽一倍。
SFTP_OP_TIMEOUT_SECONDS = 60.0
SFTP_SLOW_OP_TIMEOUT_SECONDS = 120.0


async def _sftp_op(awaitable: Any, desc: str, *, timeout: float = SFTP_OP_TIMEOUT_SECONDS) -> Any:
    """为远端 SFTP 操作加超时。超时转成明确的 502 错误。"""
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout)
    except TimeoutError:
        raise ConnectionException(ErrorCode.TIMEOUT, f"SFTP 操作超时：{desc}（{timeout:.0f}s）") from None


def normalize_remote_path(path: str) -> str:
    """规范化并校验远程路径。拒绝相对路径、`..`、NUL。"""
    if not path or "\x00" in path:
        raise InvalidArgumentException("远程路径无效")
    if not path.startswith("/"):
        raise InvalidArgumentException("远程路径必须是绝对路径")
    segments = path.split("/")
    if any(seg == ".." for seg in segments):
        raise InvalidArgumentException("不允许路径穿越（..）")
    normalized = posixpath.normpath(path)
    if not normalized.startswith("/"):
        raise InvalidArgumentException("远程路径无效")
    return normalized


class _SftpContext:
    """单个请求内的 SFTP 会话上下文。"""

    def __init__(self, asset: Any, sftp: Any, connector: SSHConnector) -> None:
        self.asset = asset
        self.sftp = sftp
        self.connector = connector

    async def __aenter__(self) -> _SftpContext:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        try:
            # asyncssh 3.x 起 SFTPClient.exit() 为同步方法，旧版本返回 awaitable
            result = self.sftp.exit()
            if inspect.isawaitable(result):
                await result
        finally:
            await self.connector.close()


async def _authorize(user_id: int, asset_id: int, action: str, trace_id: str | None) -> Any:
    asset = await asset_repo.get_asset(asset_id)
    if asset is None:
        raise PermissionDeniedException(f"Asset {asset_id} not accessible")
    ok = await auth_service.check_permission(
        user_id,
        "terminal",
        int(asset["group_id"]) if asset.get("group_id") is not None else None,
        action=action,
        trace_id=trace_id,
    )
    if not ok:
        raise PermissionDeniedException("没有该资产的 SFTP 访问权限")
    if not asset.get("credential_id"):
        raise InvalidArgumentException("资产尚未绑定凭证")
    return asset


async def open_sftp(user_id: int, asset_id: int, *, trace_id: str | None = None) -> _SftpContext:
    asset = await _authorize(user_id, asset_id, "sftp.open", trace_id)
    cred = await get_credential_for_connector(int(asset["credential_id"]))
    connector = await build_connector_for_asset(
        asset=asset,
        credential_decrypted=cred,
        prefer_protocol="ssh",
        allow_fallback=False,
    )
    if not isinstance(connector, SSHConnector):
        await connector.close()
        raise InvalidArgumentException("SFTP 仅支持 SSH 资产，不支持 Telnet")
    try:
        # 打开 SFTP 会话也必须有时限：远端协商卡死时请求不能永久挂起
        sftp = await _sftp_op(connector.open_sftp(), "打开 SFTP 会话")
    except BaseException:
        await connector.close()
        raise
    return _SftpContext(asset, sftp, connector)


async def list_directory(
    user_id: int,
    asset_id: int,
    path: str,
    *,
    trace_id: str | None = None,
) -> list[dict[str, Any]]:
    remote = normalize_remote_path(path)
    async with await open_sftp(user_id, asset_id, trace_id=trace_id) as ctx:
        entries = await _sftp_op(ctx.sftp.readdir(remote), f"列目录 {remote}")
        try:
            results: list[dict[str, Any]] = []
            for entry in entries:
                # asyncssh 返回 SFTPName(filename, longname, attrs)，兼容旧版 (name, attrs) 元组
                if isinstance(entry, tuple):
                    name, attrs = entry
                else:
                    name, attrs = entry.filename, entry.attrs
                if isinstance(name, bytes):
                    name = name.decode("utf-8", "surrogateescape")
                permissions = int(getattr(attrs, "permissions", 0) or 0)
                is_dir = getattr(attrs, "type", None) == 2 or stat.S_ISDIR(permissions)
                full = posixpath.join(remote, name)
                results.append(
                    {
                        "name": name,
                        "path": full,
                        "is_dir": bool(is_dir),
                        "size": int(getattr(attrs, "size", 0) or 0),
                        "mtime": int(getattr(attrs, "mtime", 0) or 0),
                        "mode": permissions,
                    }
                )
            results.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
            await _audit(trace_id, user_id, "sftp.list", asset_id, {"path": remote, "count": len(results)})
            return results
        except Exception:
            await _audit_failed(trace_id, user_id, "sftp.list", asset_id, remote)
            raise


async def _read_sftp_capped(fh: Any, limit: int, desc: str) -> bytes:
    """分块读取 SFTP 文件并强制累计字节上限。

    不能只信任 `stat().size` 后一次性 `read()`：文件可能在 stat 与读取之间增长，
    或远端返回与属性不符的数据，导致内存被打满。这里按 64KB 分块累计，
    超限立即中止；整个读取共享一个总时限，防止服务端慢速滴灌无限拖长。
    """
    chunks: list[bytes] = []
    total = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SFTP_SLOW_OP_TIMEOUT_SECONDS
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise ConnectionException(
                ErrorCode.TIMEOUT, f"SFTP 操作超时：{desc}（{SFTP_SLOW_OP_TIMEOUT_SECONDS:.0f}s）"
            )
        chunk = await _sftp_op(fh.read(65536), desc, timeout=min(SFTP_OP_TIMEOUT_SECONDS, remaining))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise InvalidArgumentException(f"文件过大（超过上限 {limit} 字节），已中止下载")
        chunks.append(chunk)
    return b"".join(chunks)


async def download_file(
    user_id: int,
    asset_id: int,
    path: str,
    *,
    trace_id: str | None = None,
) -> bytes:
    remote = normalize_remote_path(path)
    async with await open_sftp(user_id, asset_id, trace_id=trace_id) as ctx:
        stat = await _sftp_op(ctx.sftp.stat(remote), f"读取属性 {remote}")
        size = int(getattr(stat, "size", 0) or 0)
        limit = max_download_bytes()
        if size > limit:
            raise InvalidArgumentException(f"文件过大（{size} 字节，上限 {limit}）")
        fh = ctx.sftp.open(remote, "rb")
        try:
            data = await _read_sftp_capped(fh, limit, f"下载 {remote}")
        finally:
            result = fh.close()
            if inspect.isawaitable(result):
                await result
        await _audit(trace_id, user_id, "sftp.download", asset_id, {"path": remote, "bytes": len(data)})
        return data


async def upload_file(
    user_id: int,
    asset_id: int,
    path: str,
    data: bytes,
    *,
    trace_id: str | None = None,
) -> dict[str, Any]:
    limit = max_upload_bytes()
    if len(data) > limit:
        raise InvalidArgumentException(f"上传内容过大（{len(data)} 字节，上限 {limit}）")
    remote = normalize_remote_path(path)
    async with await open_sftp(user_id, asset_id, trace_id=trace_id) as ctx:
        fh = ctx.sftp.open(remote, "wb")
        try:
            await _sftp_op(fh.write(data), f"上传 {remote}", timeout=SFTP_SLOW_OP_TIMEOUT_SECONDS)
        finally:
            result = fh.close()
            if inspect.isawaitable(result):
                await result
        await _audit(trace_id, user_id, "sftp.upload", asset_id, {"path": remote, "bytes": len(data)})
        return {"path": remote, "bytes": len(data)}


async def delete_path(
    user_id: int,
    asset_id: int,
    path: str,
    *,
    trace_id: str | None = None,
) -> None:
    remote = normalize_remote_path(path)
    if remote == "/":
        raise InvalidArgumentException("不能删除根目录")
    async with await open_sftp(user_id, asset_id, trace_id=trace_id) as ctx:
        stat = await _sftp_op(ctx.sftp.stat(remote), f"读取属性 {remote}")
        if stat.type == 2:
            await _sftp_op(ctx.sftp.rmtree(remote), f"删除目录 {remote}", timeout=SFTP_SLOW_OP_TIMEOUT_SECONDS)
        else:
            await _sftp_op(ctx.sftp.remove(remote), f"删除 {remote}")
        await _audit(trace_id, user_id, "sftp.delete", asset_id, {"path": remote})


async def make_directory(
    user_id: int,
    asset_id: int,
    path: str,
    *,
    trace_id: str | None = None,
) -> dict[str, str]:
    remote = normalize_remote_path(path)
    async with await open_sftp(user_id, asset_id, trace_id=trace_id) as ctx:
        await _sftp_op(ctx.sftp.mkdir(remote), f"创建目录 {remote}")
        await _audit(trace_id, user_id, "sftp.mkdir", asset_id, {"path": remote})
        return {"path": remote}


async def rename_path(
    user_id: int,
    asset_id: int,
    src: str,
    dst: str,
    *,
    trace_id: str | None = None,
) -> dict[str, str]:
    source = normalize_remote_path(src)
    target = normalize_remote_path(dst)
    async with await open_sftp(user_id, asset_id, trace_id=trace_id) as ctx:
        await _sftp_op(ctx.sftp.rename(source, target), f"重命名 {source} → {target}")
        await _audit(trace_id, user_id, "sftp.rename", asset_id, {"from": source, "to": target})
        return {"from": source, "to": target}


async def _audit(
    trace_id: str | None,
    user_id: int,
    action: str,
    asset_id: int,
    detail: dict[str, Any],
) -> None:
    await audit_repo.log_event(
        action=action,
        object_type="asset",
        object_id=str(asset_id),
        result="success",
        user_id=user_id,
        trace_id=trace_id,
        detail=detail,
    )


async def _audit_failed(trace_id: str | None, user_id: int, action: str, asset_id: int, path: str) -> None:
    await audit_repo.log_event(
        action=action,
        object_type="asset",
        object_id=str(asset_id),
        result="failed",
        user_id=user_id,
        trace_id=trace_id,
        detail={"path": path},
    )
