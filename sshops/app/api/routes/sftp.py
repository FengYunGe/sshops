"""SFTP API 路由 —— 仅 SSH 资产。

上传使用原始请求体（避免引入 python-multipart 依赖）：
    POST /api/sftp/{asset_id}/upload?path=/tmp/app.log
    Body: 文件二进制内容（≤10MB）
"""

from __future__ import annotations

import posixpath
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response

from ...services import sftp_service
from .. import deps

router = APIRouter(prefix="/api/sftp", tags=["sftp"])


@router.get("/{asset_id}/list")
async def list_dir(
    request: Request,
    asset_id: int,
    path: str = "/",
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    return await sftp_service.list_directory(
        current_user["user_id"], asset_id, path, trace_id=deps.get_trace_id(request)
    )


@router.get("/{asset_id}/download")
async def download(
    request: Request,
    asset_id: int,
    path: str,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Response:
    data = await sftp_service.download_file(
        current_user["user_id"], asset_id, path, trace_id=deps.get_trace_id(request)
    )
    filename = posixpath.basename(path.rstrip("/")) or "download"
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


async def _read_limited_body(request: Request, limit: int) -> bytes:
    """流式读取请求体，超过 limit 立即中止，不把超限内容全部读入内存。

    不信任 Content-Length（可缺失或说谎）：先做快速预检，再按实际字节累计校验。
    超过 limit 时最多只缓冲 limit + 一个 chunk，避免拿 100MB 请求体打满内存。
    """
    from ...exceptions import InvalidArgumentException

    declared = request.headers.get("content-length")
    if declared:
        try:
            parsed = int(declared)
        except ValueError:
            raise InvalidArgumentException("Content-Length 无效") from None
        if parsed < 0:
            raise InvalidArgumentException("Content-Length 无效")
        if parsed > limit:
            raise InvalidArgumentException(f"上传文件超过上限（{limit} 字节）")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise InvalidArgumentException(f"上传文件超过上限（{limit} 字节）")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/{asset_id}/upload")
async def upload(
    request: Request,
    asset_id: int,
    path: str,
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    # 流式预检：超过 SFTP_MAX_UPLOAD_BYTES 的请求在读取过程中即被拒绝
    data = await _read_limited_body(request, sftp_service.max_upload_bytes())
    return await sftp_service.upload_file(
        current_user["user_id"], asset_id, path, data, trace_id=deps.get_trace_id(request)
    )


@router.post("/{asset_id}/mkdir")
async def mkdir(
    request: Request,
    asset_id: int,
    body: dict[str, str],
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    return await sftp_service.make_directory(
        current_user["user_id"], asset_id, body.get("path", ""), trace_id=deps.get_trace_id(request)
    )


@router.post("/{asset_id}/delete")
async def delete(
    request: Request,
    asset_id: int,
    body: dict[str, str],
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    await sftp_service.delete_path(
        current_user["user_id"], asset_id, body.get("path", ""), trace_id=deps.get_trace_id(request)
    )
    return {"ok": True}


@router.post("/{asset_id}/rename")
async def rename(
    request: Request,
    asset_id: int,
    body: dict[str, str],
    current_user: dict[str, Any] = Depends(deps.get_current_user),
) -> Any:
    return await sftp_service.rename_path(
        current_user["user_id"],
        asset_id,
        body.get("from", ""),
        body.get("to", ""),
        trace_id=deps.get_trace_id(request),
    )
